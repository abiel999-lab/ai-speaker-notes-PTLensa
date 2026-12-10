import io
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openai import APITimeoutError
from pptx import Presentation
from sqlalchemy import select

from app.api.routes import router
from app.core.config import Settings
from app.core.database import CreditLedgerRow, DatabaseManager
from app.core.entitlements import EntitlementService
from app.core.postgres_job_store import PostgresJobStore
from app.services.integrity import PptxIntegrityValidator
from app.services.jobs import JobProcessor
from app.services.notes.openai_generator import DeckBrief, OpenAINotesGenerator, SlideNote, SlideNotesBatch
from app.services.notes_writer import PptxNotesWriter
from app.services.pipeline import PresentationPipeline
from app.services.ppt_parser import PptxParser


def parsed(value):
    return SimpleNamespace(output=[SimpleNamespace(type="message", content=[SimpleNamespace(parsed=value)])])


@pytest.fixture
def service(tmp_path, monkeypatch):
    settings = Settings(auth_enabled=False, storage_dir=tmp_path, openai_api_key="test",
                        max_active_jobs_per_user=1, max_active_notes_jobs=1, job_internal_retries=1)
    db = DatabaseManager(f"sqlite:///{(tmp_path / 'test.sqlite').as_posix()}")
    db.init_schema()
    now = datetime.now(UTC)
    db.set_subscription("local-user", plan="pro", provider="paddle",
                        current_period_start=now - timedelta(days=1), current_period_end=now + timedelta(days=20))
    store = PostgresJobStore(tmp_path / "jobs", db)
    entitlements = EntitlementService(db, settings)
    parser = PptxParser()
    generator = OpenAINotesGenerator(api_key="test", client=Mock(), batch_size=1, use_vision=False)
    monkeypatch.setattr(generator, "_request_deck_brief",
                        lambda *_, **__: parsed(DeckBrief(presentation_purpose="Test", narrative_arc="Test")))
    pipeline = PresentationPipeline(
        parser=parser, generator_factory=Mock(get=Mock(return_value=generator)),
        notes_writer=PptxNotesWriter(), integrity_validator=PptxIntegrityValidator(parser),
        settings=settings,
    )
    processor = JobProcessor(store, pipeline, entitlements=entitlements, max_concurrent_jobs=1)
    app = FastAPI()
    app.include_router(router)
    app.state.settings, app.state.db, app.state.store = settings, db, store
    app.state.entitlements, app.state.processor, app.state.parser = entitlements, processor, parser

    deck = Presentation()
    for number in (1, 2):
        slide = deck.slides.add_slide(deck.slide_layouts[5])
        slide.shapes.title.text = f"Slide {number}"
    file = io.BytesIO()
    deck.save(file)

    def submit(client, submission):
        return client.post("/api/v1/jobs", files={"file": ("source.pptx", file.getvalue())},
                           data={"engine": "openai", "client_job_id": submission})

    def balance():
        return entitlements.credit_snapshot("local-user")["total"]

    def ledger(job_id):
        with db.session() as session:
            return list(session.scalars(select(CreditLedgerRow).where(CreditLedgerRow.job_id == job_id)
                                        .order_by(CreditLedgerRow.id)))

    return app, generator, submit, balance, ledger


def test_queue_full_and_repeated_submission_do_not_reserve_extra_credits(service, monkeypatch):
    app, generator, submit, balance, ledger = service
    started, release = Event(), Event()

    def notes(*, batch, **_):
        started.set()
        assert release.wait(5)
        number = batch[0].number
        return parsed(SlideNotesBatch(slides=[SlideNote(slide_number=number, speaker_notes=f"Notes {number}")]))

    monkeypatch.setattr(generator, "_request_notes_batch", notes)
    opening = balance()
    first, extra = str(uuid4()), str(uuid4())
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(submit, client, first)
        try:
            assert started.wait(5)
            same = submit(client, first)
            refused = submit(client, extra)
            assert same.status_code == 202 and same.json()["status"] == "processing"
            assert refused.status_code == 429 and refused.headers["retry-after"] == "5"
            assert balance() == opening - 2
        finally:
            release.set()
        current = running.result(timeout=5)
        assert current.status_code == 202 and current.json()["id"] == same.json()["id"]
        accepted_after = submit(client, extra)
        assert accepted_after.status_code == 202, accepted_after.text
        for response in (current, accepted_after):
            job_id = response.json()["id"]
            status = client.get(f"/api/v1/jobs/{job_id}")
            assert status.json()["status"] == "completed", status.text
            assert [item.event_type for item in ledger(job_id)] == ["slide_reservation"]
        assert balance() == opening - 4


@pytest.mark.parametrize("extended_outage", [False, True])
def test_timeout_resumes_checkpoint_and_preserves_download_and_billing(service, monkeypatch, extended_outage):
    app, generator, submit, balance, ledger = service
    calls = []
    timeouts = 2 if extended_outage else 1
    monkeypatch.setattr("app.services.jobs.time", SimpleNamespace(sleep=lambda _: None))

    def notes(*, batch, **_):
        nonlocal timeouts
        number = batch[0].number
        calls.append(number)
        if number == 2 and timeouts:
            timeouts -= 1
            raise APITimeoutError(request=httpx.Request("POST", "https://fixture.invalid"))
        return parsed(SlideNotesBatch(slides=[SlideNote(slide_number=number, speaker_notes=f"AI notes {number}")]))

    monkeypatch.setattr(generator, "_request_notes_batch", notes)
    opening = balance()
    with TestClient(app) as client:
        accepted = submit(client, str(uuid4()))
        assert accepted.status_code == 202, accepted.text
        job_id = accepted.json()["id"]
        endpoint = f"/api/v1/jobs/{job_id}"
        state = client.get(endpoint).json()
        if extended_outage:
            assert state["status"] == "failed" and state["credit_refunded"]
            assert balance() == opening
            recovery_url = state["recovery_download_url"]
            placeholder = client.get(recovery_url)
            assert placeholder.status_code == 200
            slides = Presentation(io.BytesIO(placeholder.content)).slides
            assert slides[0].notes_slide.notes_text_frame.text == "AI notes 1"
            assert slides[1].notes_slide.notes_text_frame.text == "Slide 2"
            assert client.post(endpoint + "/retry").status_code == 202
            assert client.get(recovery_url).content == placeholder.content
        state = client.get(endpoint).json()
        assert state["status"] == "completed", state
        url = state["download_url"]
        response = client.get(url)
        assert response.status_code == 200
        assert client.head(url).headers["accept-ranges"] == "bytes"
        offset = 1024
        suffix = client.get(url, headers={"Range": f"bytes={offset}-", "If-Range": response.headers["etag"]})
        assert suffix.status_code == 206
        assert response.content[:offset] + suffix.content == response.content
        assert client.get(url).content == response.content
        assert [slide.notes_slide.notes_text_frame.text
                for slide in Presentation(io.BytesIO(response.content)).slides] == ["AI notes 1", "AI notes 2"]
        assert calls.count(1) == 1
        assert balance() == opening - 2
        types = [item.event_type for item in ledger(job_id)]
        assert types == (["slide_reservation", "slide_refund", "slide_reservation"] if extended_outage else ["slide_reservation"])


def test_refund_reservation_at_most_once_even_with_different_retry_keys(service):
    app, _, _, balance, ledger = service
    opening = balance()
    state = app.state
    key = "refund-once-fixture"
    state.entitlements.reserve_slide_credits("local-user", credits=3, job_id=key, idempotency_key=key)
    for refund_key in ("original", "after-restart"):
        state.entitlements.refund_slide_credits("local-user", reservation_key=key, idempotency_key=refund_key)
    assert balance() == opening
    assert [item.event_type for item in ledger(key)] == ["slide_reservation", "slide_refund"]
