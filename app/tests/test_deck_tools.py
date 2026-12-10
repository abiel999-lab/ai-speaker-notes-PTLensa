import io
import json
from datetime import UTC, datetime
from email import policy
from email.parser import BytesParser
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pptx import Presentation
from pptx.enum.text import PP_ALIGN
from pptx.util import Inches
from xlsxwriter import Workbook

from app.api import deck_tools as api
from app.api.deck_tools import router
from app.core.auth import COOKIE_NAME, SessionManager
from app.core.config import Settings
from app.core.database import DatabaseChatHistoryStore, DatabaseManager
from app.core.entitlements import EntitlementService, PlanLimitError
from app.services import chat, deck_tasks
from app.services.ppt_editor import PPTX_TYPE
from app.services.ppt_parser import PptxParser
from app.services.update_attachment import attachment_text


def test_restart_after_validated_export_keeps_download(tmp_path, presentation):
    from time import time

    state = {"kind": "update", "status": "processing", "updated": time() - deck_tasks.STALE_SECONDS - 1}
    (tmp_path / "result.pptx").write_bytes(presentation)
    deck_tasks.save(tmp_path, state)
    assert deck_tasks.read(tmp_path)["status"] == "failed"

    deck_tasks.save(tmp_path, {**state, "output_validated": True})
    recovered = deck_tasks.read(tmp_path)
    assert recovered["status"] == "completed"
    assert recovered["progress"] == 100
    assert (tmp_path / "result.pptx").read_bytes() == presentation


@pytest.fixture
def presentation():
    deck = Presentation()
    first = deck.slides.add_slide(deck.slide_layouts[1])
    first.shapes.title.text = "October report"
    line = first.placeholders[1].text_frame.paragraphs[0]
    line.add_run().text = "Sales were "
    run = line.add_run()
    run.text = "12"
    run.font.bold = True
    line.add_run().text = " units, against a target of 120."
    first.notes_slide.notes_text_frame.text = "Final sales were confirmed."
    second = deck.slides.add_slide(deck.slide_layouts[1])
    second.shapes.title.text = "Private hidden slide"
    second.element.set("show", "0")
    result = io.BytesIO()
    deck.save(result)
    return result.getvalue()


class Model:
    def __init__(self):
        self.responses = self
        self.answers = []
        self.calls = []

    def with_options(self, **_):
        return self

    def create(self, **kwargs):
        assert "json" in kwargs["input"].splitlines()[0].lower()
        self.calls.append(kwargs)
        answer = self.answers.pop(0)
        return SimpleNamespace(output_text=answer if isinstance(answer, str) else json.dumps(answer))


class Quota:
    def __init__(self):
        self.used = 0
        self.blocked = False
        self.available = 1000
        self.reservations = {}

    def reserve_chat_message(self, owner, *, request_id=None):
        assert owner == "alice"
        if self.blocked:
            raise PlanLimitError("Quota spent.", code="chat_quota_exhausted")
        if request_id and request_id in self.reservations:
            return
        if request_id:
            self.reservations[request_id] = 1
        self.used += 1

    def release_chat_message(self, owner, *, request_id=None):
        assert owner == "alice"
        self.used -= self.reservations.pop(request_id, 0) if request_id else 1

    def finish_chat_message(self, owner, *, request_id):
        assert owner == "alice"
        self.reservations.pop(request_id, None)

    def account_snapshot(self, owner):
        return {"plan": "pro", "credits": {"total": self.available}}

    def reserve_slide_credits(self, owner, *, credits, idempotency_key, **kwargs):
        if idempotency_key in self.reservations:
            return
        self.reservations[idempotency_key] = credits
        self.used += credits
        self.reserved = credits

    def refund_slide_credits(self, owner, *, reservation_key, **kwargs):
        self.used -= self.reservations.pop(reservation_key, 0)


@pytest.fixture
def service(tmp_path):
    app = FastAPI()
    app.include_router(router)
    model, quota = Model(), Quota()
    settings = app.state.settings = Settings(auth_enabled=True, storage_dir=tmp_path)
    manager = app.state.session_manager = SessionManager("local-test-secret-for-session-signing")
    app.state.parser = PptxParser()
    app.state.entitlements = quota
    app.state.chat_service = SimpleNamespace(client=model, settings=settings)
    cookie, identity = manager.issue("alice", terms_version=settings.terms_version)
    return TestClient(app, cookies={COOKIE_NAME: cookie}), {"X-CSRF-Token": identity.csrf}, app, model, quota


def files_for(data):
    return {"file": ("report.pptx", data, PPTX_TYPE)}


class InterruptedWorker(BaseException):
    pass


@pytest.mark.parametrize("kind,form,answer,charge", [
    ("qa", {"count": 3}, {"items": [{"question": "What were sales?", "answer": "12 units", "slides": [1]}]}, 1),
    ("fix", {"fix_mode": "improve", "font": "Aptos", "slides": "1"},
     {"edits": [], "rewrites": [], "tables": []}, 1),
    ("update", {"instruction": "Add a summary", "model": "gpt-6.2-sol", "exact_new_slides": 1},
     {"add_slides": [{"title": "Summary", "text": "Sales were 12 units.", "template_slide": 1}],
      "copy_attachment": False}, 6),
])
def test_deck_job_resumes_after_ai_without_reupload_or_double_charge(
    service, presentation, monkeypatch, kind, form, answer, charge,
):
    client, headers, app, model, quota = service
    model.answers = [answer]
    task_id = uuid4()
    url = f"/api/v1/deck-tools/{kind}/jobs/{task_id}"
    path = deck_tasks.task_path(app.state.settings.storage_dir, "alice", task_id)
    with monkeypatch.context() as patch:
        patch.setattr(api, "schedule_deck_tasks", lambda _: None)
        assert client.post(url, headers=headers, files=files_for(presentation), data=form).status_code == 202
        real_checkpoint = deck_tasks.checkpointed_generation

        def interrupted_checkpoint(path):
            def interrupt_after_result(*args, **kwargs):
                result = real_checkpoint(path)(*args, **kwargs)
                if kind == "qa":
                    raise InterruptedWorker
                return result
            return interrupt_after_result

        def interrupt_before_export(edited, output):
            edited.file.close()
            raise InterruptedWorker

        patch.setattr(deck_tasks, "checkpointed_generation", interrupted_checkpoint)
        patch.setattr(api, "save_output", interrupt_before_export)
        with pytest.raises(InterruptedWorker):
            api.run_task(app.state, path, deck_tasks.read(path))
    assert quota.used == charge and len(model.calls) == 1
    assert (path / "input.pptx").is_file()
    assert not (path / "result.pptx").exists()
    monkeypatch.setattr(api, "render_fix_preview", lambda *_: [])
    api.schedule_deck_tasks(app.state)
    assert wait_for_job(client, url)["status"] == "completed"
    result = client.get(url + "/download")
    assert result.status_code == 200
    if kind == "qa":
        assert "12 units" in result.text
    else:
        assert len(Presentation(io.BytesIO(result.content)).slides) == (3 if kind == "update" else 2)
    assert quota.used == charge and len(model.calls) == 1


def test_deck_queue_caps_pending_work_and_drains_fifo(service, presentation, monkeypatch):
    client, headers, app, model, quota = service
    base = "/api/v1/deck-tools/qa/jobs/"
    submitted = []
    seen = []
    actual_run = api.run_task

    def track_run(state, path, record):
        seen.append(record["id"])
        actual_run(state, path, record)

    monkeypatch.setattr(api, "run_task", track_run)
    with monkeypatch.context() as patch:
        patch.setattr(api, "schedule_deck_tasks", lambda _: None)
        for _ in range(deck_tasks.QUEUE_LIMIT):
            task_id = str(uuid4())
            assert client.post(base + task_id, headers=headers, files=files_for(presentation)).status_code == 202
            submitted.append(task_id)
        assert client.post(base + str(uuid4()), headers=headers, files=files_for(presentation)).status_code == 429
        assert client.post(base + submitted[0], headers=headers).status_code == 202
    model.answers = [{"items": [{"question": "Q", "answer": "A", "slides": [1]}]}] * len(submitted)
    api.schedule_deck_tasks(app.state)
    for task_id in submitted:
        assert wait_for_job(client, base + task_id)["status"] == "completed"
    assert seen == submitted
    assert quota.used == len(submitted)


def test_deck_ai_timeout_retries_same_saved_job_and_reservation(service, presentation, monkeypatch):
    client, headers, app, model, quota = service
    task_id = uuid4()
    url = f"/api/v1/deck-tools/qa/jobs/{task_id}"
    path = deck_tasks.task_path(app.state.settings.storage_dir, "alice", task_id)
    model.answers = [{"items": [{"question": "What were sales?", "answer": "12 units", "slides": [1]}]}]
    create = model.create
    attempts = []

    def timeout_then_complete(**kwargs):
        attempts.append(kwargs)
        if len(attempts) <= 2:
            raise TimeoutError("Fixture AI timeout")
        return create(**kwargs)

    monkeypatch.setattr(model, "create", timeout_then_complete)
    with monkeypatch.context() as patch:
        patch.setattr(api, "schedule_deck_tasks", lambda _: None)
        assert client.post(url, headers=headers, files=files_for(presentation)).status_code == 202
        api.run_task(app.state, path, deck_tasks.read(path))
        saved = deck_tasks.read(path)
        assert saved["status"] == "processing" and saved["retry_at"] > 0
        assert quota.used == 1 and (path / "input.pptx").is_file()
        saved["retry_at"] = 0
        deck_tasks.save(path, saved)
    api.schedule_deck_tasks(app.state)
    assert wait_for_job(client, url)["status"] == "completed"
    assert "12 units" in client.get(url + "/download").text
    assert quota.used == 1 and len(attempts) == 3


@pytest.mark.parametrize("mode", ["general", "rag"])
def test_chat_interrupt_releases_reserved_turn_and_can_answer_again(tmp_path, presentation, mode):
    db = DatabaseManager(f"sqlite:///{(tmp_path / 'test.sqlite').as_posix()}")
    db.init_schema()
    settings = Settings(storage_dir=tmp_path)
    entitlements = EntitlementService(db, settings)
    directory = tmp_path / "presentation"
    directory.mkdir()
    if mode == "rag":
        source = directory / "input.pptx"
        source.write_bytes(presentation)
        deck, _ = PptxParser().parse_with_notes(source)
        (directory / "presentation.json").write_text(deck.model_dump_json(), encoding="utf-8")
    owner, job_id = "alice", str(uuid4()) if mode == "rag" else None
    scope = {"owner": owner, "mode": mode, "scope_key": job_id or "general", "job_id": job_id}
    history_store = DatabaseChatHistoryStore(db)

    def interrupted(**_):
        assert history_store.load(**scope)[-1]["status"] == "processing"
        raise InterruptedWorker

    def service(create):
        client = SimpleNamespace(responses=SimpleNamespace(create=create))
        return chat.JobChatService(settings, client=client, history_store=history_store, entitlements=entitlements)

    def ask(service):
        if mode == "rag":
            return service.ask(job_dir=directory, owner=owner, job_id=job_id, message="What were sales?")
        return service.ask_general(chat_dir=directory, owner=owner, message="What were sales?")

    before = service(interrupted)
    with pytest.raises(InterruptedWorker), before.active_turn(directory, **scope):
        with pytest.raises(chat.ChatBusyError), before.active_turn(directory, **scope):
            pass
        ask(before)
    assert db.get_monthly_usage(owner)["chat_messages"] == 1
    recovered = service(lambda **_: SimpleNamespace(output_text="12 units"))
    history = recovered.visible_history(directory, **scope)
    assert history[-1]["status"] == "failed"
    assert recovered.turns(history) == 0
    assert db.get_monthly_usage(owner)["chat_messages"] == 0
    with recovered.active_turn(directory, **scope):
        assert ask(recovered).answer == "12 units"
    assert recovered.turns(recovered.visible_history(directory, **scope)) == 1
    assert db.get_monthly_usage(owner)["chat_messages"] == 1


def test_chat_reservation_is_idempotent_and_refunds_original_month(tmp_path):
    db = DatabaseManager(f"sqlite:///{(tmp_path / 'test.sqlite').as_posix()}")
    db.init_schema()
    dec = datetime(2026, 12, 31, tzinfo=UTC)
    jan = datetime(2027, 1, 1, tzinfo=UTC)
    assert db.reserve_monthly_usage("alice", counter="chat_messages", limit=3, now=dec, request_id="abc")[0]
    assert db.reserve_monthly_usage("alice", counter="chat_messages", limit=3, now=jan, request_id="abc")[0]
    assert db.reserve_monthly_usage("alice", counter="chat_messages", limit=3, now=jan)[0]
    assert db.get_monthly_usage("alice", now=dec)["chat_messages"] == 1
    db.release_chat_usage_reservation("alice", "abc")
    db.release_chat_usage_reservation("alice", "abc")
    assert db.get_monthly_usage("alice", now=dec)["chat_messages"] == 0
    assert db.get_monthly_usage("alice", now=jan)["chat_messages"] == 1


def test_credit_check_covers_fixer_selection_and_blocks_before_ai(service, presentation):
    client, headers, _, model, quota = service
    quota.available = 2
    base = "/api/v1/deck-tools/fix"
    estimate = client.post(base + "/preflight", headers=headers, files=files_for(presentation))
    assert estimate.status_code == 200
    assert estimate.json() == {
        "slides": 2, "required_credits": 2, "available_credits": 2,
        "rates": {"gpt-6-luna": 1, "gpt-6.1-terra": 3, "gpt-6.2-sol": 6},
    }
    url = base + "/jobs/" + str(uuid4())
    response = client.post(url, headers=headers, files=files_for(presentation),
                           data={"fix_mode": "improve", "model": "gpt-6.1-terra", "slides": "1,1"})
    assert response.status_code == 402
    assert response.json()["detail"]["required_credits"] == 3
    assert response.json()["detail"]["shortfall_credits"] == 1
    assert client.get(url).status_code == 404
    assert not model.calls and quota.used == 0


def test_update_credit_check_uses_new_slide_limit_and_preserves_exact_balance(service, presentation, monkeypatch):
    client, headers, _, model, quota = service
    quota.available = 3
    base = "/api/v1/deck-tools/update"
    quote = client.get(base + "/credits", params={"model": "gpt-6.1-terra", "max_new_slides": 1})
    assert quote.status_code == 200
    assert quote.json()["required_credits"] == quote.json()["available_credits"] == 3
    model.answers = [{"add_slides": [{"title": "October update", "text": "More details", "template_slide": 1}],
                      "copy_attachment": False}]
    monkeypatch.setattr("app.api.deck_tools.render_fix_preview", lambda *_: {"items": [], "total": 0})
    url = base + "/jobs/" + str(uuid4())
    params = {"instruction": "Add an October update", "model": "gpt-6.1-terra", "max_new_slides": 2}
    response = client.post(url, headers=headers, files=files_for(presentation), data=params)
    assert response.status_code == 402
    assert not model.calls and quota.used == 0
    params["max_new_slides"] = 1
    response = client.post(url, headers=headers, files=files_for(presentation), data=params)
    assert response.status_code == 202
    assert wait_for_job(client, url)["status"] == "completed"
    assert quota.used == 3


def decode_result(response):
    assert response.status_code == 200, response.text[:400]
    header = f'Content-Type: {response.headers["content-type"]}\r\n\r\n'.encode()
    parts = list(BytesParser(policy=policy.default).parsebytes(header + response.content).iter_parts())
    return json.loads(parts[0].get_payload(decode=True)), Presentation(io.BytesIO(parts[1].get_payload(decode=True)))


def test_qa_uses_slide_notes_and_requested_language(service, presentation):
    client, headers, _, model, quota = service
    model.answers = [{"items": [{"question": "Total sales?", "answer": "12 units.", "slides": [99, 1, 2, 1]}]}]
    response = client.post("/api/v1/deck-tools/qa", files=files_for(presentation),
                           headers=headers, data={"language": "English"})
    assert response.json()["items"][0]["slides"] == [1]
    payload = json.loads(model.calls[0]["input"].split("\n", 1)[1])
    assert payload["output_language"] == "English"
    assert [slide["slide"] for slide in payload["slides"]] == [1]
    assert "Final sales were confirmed." in payload["slides"][0]["text"]
    assert model.calls[0]["store"] is False
    assert quota.used == 1


def test_qa_checks_csrf_origin_ownership_and_quota(service, presentation):
    client, headers, app, model, quota = service
    path = "/api/v1/deck-tools/qa"
    assert client.post(path, files=files_for(presentation)).status_code == 403
    assert client.post(path, files=files_for(presentation), headers={
        **headers, "Origin": "https://example.invalid",
    }).status_code == 403
    app.state.store = SimpleNamespace(get=lambda _: SimpleNamespace(owner="bob"))
    result = client.post(path, data={"job_id": str(uuid4())}, headers=headers)
    assert result.status_code == 404
    assert client.post(path, files=files_for(b"invalid"), headers=headers).status_code == 422
    quota.blocked = True
    assert client.post(path, files=files_for(presentation), headers=headers).status_code == 402
    assert model.calls == []


def test_qa_retries_invalid_provider_output_and_releases_quota(service, presentation):
    client, headers, _, model, quota = service
    model.answers = ["broken JSON", "{}"]
    response = client.post("/api/v1/deck-tools/qa", files=files_for(presentation), headers=headers)
    assert response.status_code == 502
    assert len(model.calls) == 2
    assert quota.used == 0


def test_fixer_applies_title_only_and_returns_actual_pptx(service, presentation):
    client, headers, _, model, quota = service
    model.answers = [{"edits": [{"scope": "titles", "slides": [1], "font": "Aptos",
                               "size": 28, "alignment": "center"}]}]
    response = client.post("/api/v1/deck-tools/fix", files=files_for(presentation),
                           headers=headers, data={"instruction": "Aptos 28 pt, centered title on slide 1"})
    comparison, deck = decode_result(response)
    title = deck.slides[0].shapes.title.text_frame.paragraphs[0]
    assert title.text == "October report"
    assert title.runs[0].font.name == "Aptos"
    assert title.runs[0].font.size.pt == 28
    assert title.alignment == PP_ALIGN.CENTER
    assert comparison["total"] == 1
    assert "28 pt" in comparison["items"][0]["after"]
    assert deck.slides[1].shapes.title.text == "Private hidden slide"
    assert deck.slides[0].notes_slide.notes_text_frame.text == "Final sales were confirmed."
    assert quota.used == 1


def test_deck_update_uses_source_and_preserves_run_styles(service, presentation):
    client, headers, _, model, _ = service
    model.answers = [{"replacements": [{"slide": 1, "old": "12", "new": "16"}],
                      "add_slides": [], "copy_attachment": False}]
    files = {**files_for(presentation), "attachment": ("sales.csv", b"month,sales\nNovember,16")}
    response = client.post("/api/v1/deck-tools/update", files=files, headers=headers,
                           data={"instruction": "Update actual sales", "language": "English"})
    comparison, deck = decode_result(response)
    assert json.loads(model.calls[0]["input"].split("\n", 1)[1])["attachment_excerpt"] == "month,sales\nNovember,16"
    line = deck.slides[0].placeholders[1].text_frame.paragraphs[0]
    assert line.text == "Sales were 16 units, against a target of 120."
    assert line.runs[1].font.bold
    assert comparison["items"][0]["before"] == "Sales were 12 units, against a target of 120."


def test_deck_update_copies_extracted_text_verbatim(service, presentation):
    client, headers, _, model, _ = service
    model.answers = [{"replacements": [], "add_slides": [], "copy_attachment": True}]
    document = "Ringkasan\nNilai 100 dan  200.\nSelesai."
    files = {**files_for(presentation), "attachment": ("data.txt", document.encode())}
    response = client.post("/api/v1/deck-tools/update", files=files, headers=headers,
                           data={"instruction": "Salin utuh sebagai appendix", "language": "English"})
    _, deck = decode_result(response)
    assert deck.slides[-1].shapes[1].text == document


def test_invalid_ai_edit_leaves_no_output_or_charge(service, presentation):
    client, headers, _, model, quota = service
    model.answers = [{"replacements": [{"slide": 1, "old": "Missing text", "new": "New"}],
                      "add_slides": [], "copy_attachment": False}]
    response = client.post("/api/v1/deck-tools/update", files=files_for(presentation),
                           headers=headers, data={"instruction": "Replace missing text."})
    assert response.status_code == 422
    assert quota.used == 0


def test_xlsx_extracts_cached_values_and_ignores_hidden_sheet():
    stream = io.BytesIO()
    with Workbook(stream, {"in_memory": True}) as workbook:
        values = workbook.add_worksheet("Sales")
        values.write("A1", "Units")
        values.write_formula("B1", "=4+12", None, 16)
        workbook.add_worksheet("Hidden").hide()
    text = attachment_text("sales.xlsx", stream.getvalue())
    assert text == "Sheet: Sales\nA1: Units | B1: 16"


def wait_for_job(client, url):
    deadline = monotonic() + 4
    while monotonic() < deadline:
        response = client.get(url)
        assert response.status_code == 200
        if response.json()["status"] != "processing":
            return response.json()
        sleep(0.025)
    pytest.fail("Job did not complete")


def test_fix_job_resumes_and_downloads_without_ai_or_reupload(service, presentation):
    client, headers, app, model, quota = service
    url = "/api/v1/deck-tools/fix/jobs/" + str(uuid4())
    options = {"scope": "titles", "slides": "1", "font": "Aptos", "size": "28", "alignment": "center"}
    started = client.post(url, files=files_for(presentation), data=options, headers=headers)
    assert started.status_code == 202
    saved = wait_for_job(client, url)
    assert saved["status"] == "completed"
    assert saved["comparison"]["total"] == 1
    download = client.get(url + "/download")
    assert download.status_code == 200
    title = Presentation(io.BytesIO(download.content)).slides[0].shapes.title
    assert title.text_frame.paragraphs[0].runs[0].font.name == "Aptos"
    assert client.post(url, files=files_for(presentation), data=options, headers=headers).json() == saved
    assert not model.calls and quota.used == 0
    cookie, _ = app.state.session_manager.issue("bob", terms_version=app.state.settings.terms_version)
    other = TestClient(app, cookies={COOKIE_NAME: cookie})
    assert other.get(url).status_code == 404
    assert other.get(url + "/download").status_code == 404


@pytest.mark.parametrize("selected_model", [None, "gpt-6-luna", "gpt-6.1-terra"])
def test_qa_job_polls_processing_and_applies_options_once(service, presentation, selected_model):
    client, headers, _, model, quota = service
    entered, release = Event(), Event()
    original = model.create

    def delayed(**kwargs):
        entered.set()
        assert release.wait(3)
        return original(**kwargs)

    model.create = delayed
    model.answers = [{"items": [{"question": "How many?", "answer": "12 units.", "slides": [1]}]}]
    url = "/api/v1/deck-tools/qa/jobs/" + str(uuid4())
    data = {"audience": "executive", "count": "3", "focus": "Sales", "language": "English"}
    if selected_model:
        data["model"] = selected_model
    try:
        assert client.post(url, files=files_for(presentation), data=data, headers=headers).status_code == 202
        assert entered.wait(2)
        assert client.get(url).json()["status"] == "processing"
        assert client.get(url + "/download").status_code == 404
        assert client.post(url, files=files_for(presentation), data=data, headers=headers).status_code == 202
    finally:
        release.set()
    result = wait_for_job(client, url)
    assert result["questions"][0]["answer"] == "12 units."
    assert result["model"] == model.calls[0]["model"] == (selected_model or "gpt-6-luna")
    history = client.get("/api/v1/deck-tools/qa/jobs").json()
    assert history["jobs"][0]["id"] == result["id"]
    assert history["jobs"][0]["model"] == result["model"]
    assert "questions" not in history["jobs"][0]
    download = client.get(url + "/download")
    assert download.status_code == 200 and download.headers["content-type"].startswith("text/plain")
    assert 'filename*=UTF-8\'\'report-qa.txt' in download.headers["content-disposition"]
    assert "1. How many?\n12 units.\nSlides: 1" in download.text
    assert len(model.calls) == quota.used == 1
    sent = json.loads(model.calls[0]["input"].split("\n", 1)[1])
    assert (sent["audience"], sent["question_count"], sent["focus"]) == ("executive", 3, "Sales")


def test_qa_rejects_an_unknown_model_without_ai_usage(service, presentation):
    client, headers, _, model, quota = service
    for path in ("/api/v1/deck-tools/qa", "/api/v1/deck-tools/qa/jobs/" + str(uuid4())):
        response = client.post(path, files=files_for(presentation), data={"model": "unknown"}, headers=headers)
        assert response.status_code == 422
    assert not model.calls and quota.used == 0


def test_qa_history_and_download_stay_private_and_outlive_edit_jobs(service):
    import os
    import time
    from app.services import deck_tasks

    client, _, app, _, _ = service
    storage = app.state.settings.storage_dir
    job_id = str(uuid4())
    path = deck_tasks.task_path(storage, "alice", job_id)
    path.mkdir(parents=True)
    old = time.time() - deck_tasks.TTL - 5
    deck_tasks.save(path, {"id": job_id, "kind": "qa", "filename": "Č report.pptx", "status": "completed",
                           "updated": old,
                           "questions": [{"question": "Qué?", "answer": "Sí.", "slides": [2]}]})
    os.utime(path, (old, old))
    assert deck_tasks.available(path)
    url = "/api/v1/deck-tools/qa/jobs/" + job_id
    assert client.get(url + "/download").text.endswith("Qué?\nSí.\nSlides: 2\n")
    bob, _ = app.state.session_manager.issue("bob", terms_version=app.state.settings.terms_version)
    with TestClient(app, cookies={COOKIE_NAME: bob}) as other:
        assert other.get("/api/v1/deck-tools/qa/jobs").json() == {"jobs": [], "has_more": False}
        assert other.get(url).status_code == 404
        assert other.get(url + "/download").status_code == 404


def test_update_job_reopens_result_after_completion(service, presentation):
    client, headers, _, model, _ = service
    model.answers = [{"replacements": [{"slide": 1, "old": "October", "new": "November"}],
                      "add_slides": [], "copy_attachment": False}]
    url = "/api/v1/deck-tools/update/jobs/" + str(uuid4())
    result = client.post(url, files=files_for(presentation), data={"instruction": "Update the month."}, headers=headers)
    assert result.status_code == 202
    assert wait_for_job(client, url)["status"] == "completed"
    assert Presentation(io.BytesIO(client.get(url + "/download").content)).slides[0].shapes.title.text == "November report"

def test_improve_fixer_changes_pptx_uses_terra_and_keeps_review_private(service, presentation, monkeypatch):
    client, headers, app, model, quota = service
    deck = Presentation(io.BytesIO(presentation))
    slide = deck.slides[0]
    slide.shapes.title.text = "Report ABOUT October and other stuff"
    box = slide.shapes.add_textbox(Inches(.5), Inches(3.2), Inches(5), Inches(2.1))
    box.text = "Actual: 12 units; Target: 120 units"
    box_id = box.shape_id
    source = io.BytesIO()
    deck.save(source)
    model.answers = [{
        "rewrites": [{"target": 1, "text": "October sales report"}],
        "tables": [{"target": 3, "rows": [["Metric", "Units"], ["Actual", "12"], ["Target", "120"]]}],
        "edits": [{"scope": "titles", "slides": [1], "size": 32, "bold": True}],
    }]

    def preview(settings, before, after, numbers):
        assert numbers == [1]
        (after.parent / "preview-after-1.png").write_bytes(b"preview")
        return [{"slide": 1, "before": False, "after": True}]

    monkeypatch.setattr("app.api.deck_tools.render_fix_preview", preview)
    base = "/api/v1/deck-tools/fix/jobs"
    url = base + "/" + str(uuid4())
    data = {"fix_mode": "improve", "model": "gpt-6.1-terra", "slides": "1"}
    assert client.post(url, data=data, files=files_for(source.getvalue()), headers=headers).status_code == 202
    job = wait_for_job(client, url)
    assert job["status"] == "completed", job
    assert quota.used == 3 and model.calls[0]["model"] == "gpt-6.1-terra"
    assert client.get(base).json()["jobs"][0]["mode"] == "improve"
    assert client.get(url + "/preview/after/1").content == b"preview"
    download = client.get(url + "/download")
    assert download.status_code == 200
    revised = Presentation(io.BytesIO(download.content))
    assert revised.slides[0].shapes.title.text == "October sales report"
    assert revised.slides[0].shapes.title.text_frame.paragraphs[0].runs[0].font.bold
    assert revised.slides[0].shapes.title.text_frame.paragraphs[0].runs[0].font.size.pt == 32
    table = next(shape for shape in revised.slides[0].shapes if shape.has_table)
    assert table.shape_id == box_id and table.table.cell(2, 1).text == "120"
    assert revised.slides[0].notes_slide.notes_text_frame.text == "Final sales were confirmed."
    assert revised.slides[1].element.get("show") == "0"
    bob, _ = app.state.session_manager.issue("bob", terms_version=app.state.settings.terms_version)
    with TestClient(app, cookies={COOKIE_NAME: bob}) as other:
        assert other.get(base).json()["jobs"] == []
        assert other.get(url + "/preview/after/1").status_code == 404
        assert other.get(url + "/download").status_code == 404


def test_improve_fixer_refunds_when_proposed_rewrite_alters_figures(service, presentation):
    client, headers, app, model, quota = service
    model.answers = [{"rewrites": [{"target": 1, "text": "Report for 2025"}]}]
    url = "/api/v1/deck-tools/fix/jobs/" + str(uuid4())
    assert client.post(url, data={"fix_mode": "improve"}, files=files_for(presentation), headers=headers).status_code == 202
    public_result = wait_for_job(client, url)
    assert public_result["status"] == "failed"
    assert "failure" not in public_result
    path = deck_tasks.task_path(app.state.settings.storage_dir, "alice", url.rsplit("/", 1)[-1])
    assert deck_tasks.read(path)["failure"] == {
        "category": "SLIDE_EDIT", "http_status": None, "stage": "edit_slides",
    }
    assert quota.used == 0
    assert client.get(url + "/download").status_code == 404


def test_fixer_repair_is_independent_of_ai_and_rejects_random_legacy_files(service, presentation, monkeypatch):
    client, headers, _, model, quota = service
    monkeypatch.setattr("app.api.deck_tools.render_fix_preview", lambda *args: [])

    def normalize(self, source, output, *, reexport):
        assert source.suffix == ".pptx" and reexport
        output.write_bytes(presentation)

    monkeypatch.setattr("app.api.deck_tools.PowerPointNormalizer.normalize", normalize)
    base = "/api/v1/deck-tools/fix/jobs/"
    url = base + str(uuid4())
    assert client.post(url, data={"fix_mode": "repair"}, files=files_for(presentation), headers=headers).status_code == 202
    assert wait_for_job(client, url)["status"] == "completed"
    assert client.get(url + "/download").content == presentation
    assert not model.calls and quota.used == 0
    damaged = client.post(base + str(uuid4()), data={"fix_mode": "repair"}, headers=headers,
                          files={"file": ("broken.ppt", b"random bytes")})
    assert damaged.status_code == 422

def test_repair_rebuilds_missing_package_relationship_without_losing_notes(service, presentation, monkeypatch):
    from zipfile import ZIP_DEFLATED, ZipFile

    client, headers, _, model, quota = service
    monkeypatch.setattr("app.api.deck_tools.render_fix_preview", lambda *args: [])
    damaged = io.BytesIO()
    with ZipFile(io.BytesIO(presentation)) as original, ZipFile(damaged, "w", ZIP_DEFLATED) as broken:
        for name in original.namelist():
            if name != "_rels/.rels":
                broken.writestr(name, original.read(name))
    url = "/api/v1/deck-tools/fix/jobs/" + str(uuid4())
    response = client.post(url, data={"fix_mode": "repair"}, files=files_for(damaged.getvalue()), headers=headers)
    assert response.status_code == 202
    assert wait_for_job(client, url)["status"] == "completed"
    recovered = Presentation(io.BytesIO(client.get(url + "/download").content))
    assert recovered.slides[0].notes_slide.notes_text_frame.text == "Final sales were confirmed."
    assert recovered.slides[1].element.get("show") == "0"
    assert not model.calls and quota.used == 0

def test_update_job_accepts_multiple_references(service, presentation):
    client, headers, _, model, _ = service
    model.answers = [{"replacements": [{"slide": 1, "old": "October report", "new": "November report"}],
                      "add_slides": [], "copy_attachment": False}]
    url = "/api/v1/deck-tools/update/jobs/" + str(uuid4())
    files = list(files_for(presentation).items()) + [
        ("attachment", ("sales.csv", b"sales,12")),
        ("attachment", ("minutes.txt", b"Use the November report")),
    ]
    assert client.post(url, files=files, data={"instruction":"Update the report title"}, headers=headers).status_code == 202
    assert wait_for_job(client, url)["status"] == "completed"
    assert "sales,12" in model.calls[0]["input"] and "Use the November report" in model.calls[0]["input"]
    assert client.get(url + "/download").status_code == 200

def test_powerpoint_update_appends_themed_slide_with_image_table_and_private_history(service, presentation, monkeypatch):
    import base64
    from PIL import Image
    from pptx.dml.color import RGBColor

    client, headers, app, model, quota = service
    deck = Presentation(io.BytesIO(presentation))
    source_slide = deck.slides[0]
    source_slide.background.fill.solid()
    source_slide.background.fill.fore_color.rgb = RGBColor.from_string("111827")
    source = io.BytesIO()
    deck.save(source)
    original = Presentation(io.BytesIO(source.getvalue()))
    jpeg = io.BytesIO()
    Image.new("RGB", (12, 12), (20, 30, 45)).save(jpeg, "JPEG")
    model.images = SimpleNamespace(generate=lambda **_: SimpleNamespace(
        data=[SimpleNamespace(b64_json=base64.b64encode(jpeg.getvalue()).decode())]))
    model.answers = [{"add_slides": [{"title":"November results", "text":"New results",
                      "template_slide":1, "table":[["Metric", "Value"], ["Sales", "12"]],
                      "image_prompt":"A navy illustration"}], "copy_attachment":False}]

    def preview(settings, before, output, numbers):
        assert before is None and numbers == [3]
        (output.parent / "preview-after-3.png").write_bytes(b"preview")
        return [{"slide": 3, "before": False, "after": True}]

    monkeypatch.setattr("app.api.deck_tools.render_fix_preview", preview)
    base = "/api/v1/deck-tools/update/jobs"
    url = base + "/" + str(uuid4())
    draft = "60122600-5388-8fb0-b4fb-09ba85f85d30"
    data = {"instruction":"Add one visual update slide", "model":"gpt-6.1-terra",
            "generate_images":"true", "draft":draft}
    response = client.post(url, files=files_for(source.getvalue()), data=data, headers=headers)
    assert response.status_code == 202, response.text
    job = wait_for_job(client, url)
    assert job["status"] == "completed", job
    assert quota.used == 3 and model.calls[0]["model"] == "gpt-6.1-terra"
    assert client.get(base).json()["jobs"][0]["draft"] == draft
    assert client.get(url + "/preview/after/3").content == b"preview"
    output = Presentation(io.BytesIO(client.get(url + "/download").content))
    assert len(output.slides) == 3
    assert output.slides[0].element.xml == original.slides[0].element.xml
    assert output.slides[0].notes_slide.notes_text_frame.text == "Final sales were confirmed."
    added = output.slides[2]
    assert str(added.background.fill.fore_color.rgb) == "111827"
    assert str(added.shapes[0].text_frame.paragraphs[0].runs[0].font.color.rgb) == "FFFFFF"
    assert any(shape.has_table and shape.table.cell(1, 1).text == "12" for shape in added.shapes)
    assert any(shape.shape_type == 13 for shape in added.shapes)
    bob, _ = app.state.session_manager.issue("bob", terms_version=app.state.settings.terms_version)
    with TestClient(app, cookies={COOKIE_NAME:bob}) as other:
        assert not other.get(base).json()["jobs"]
        assert other.get(url + "/preview/after/3").status_code == 404

def test_free_fixer_rejects_current_and_legacy_requests(service, presentation, monkeypatch):
    client, headers, _, _, quota = service
    monkeypatch.setattr(quota, "account_snapshot", lambda owner: {"plan":"free"})
    base = "/api/v1/deck-tools/fix"
    assert client.get(base + "/jobs").status_code == 402
    assert client.get(base + "/jobs/" + str(uuid4()) + "/download").status_code == 402
    assert client.post(base, files=files_for(presentation), data={"instruction":"Change fonts"}, headers=headers).status_code == 402
    assert client.post(base + "/jobs/" + str(uuid4()), files=files_for(presentation), data={"font":"Aptos"}, headers=headers).status_code == 402


def test_free_account_redirects_before_entering_fixer_or_translation(monkeypatch):
    from app import main
    from app.api import suite_routes, translation_routes

    owner = str(uuid4())
    pricing = "https://notepreso.com/pricing"
    state = "a" * 43
    app = FastAPI()
    app.include_router(suite_routes.router)
    app.include_router(translation_routes.router)
    app.add_api_route("/_notepreso/fixer", main.deck_tool_page, methods=["GET"])
    settings = Settings(auth_enabled=True)
    monkeypatch.setattr(main, "settings", settings)
    app.state.settings = settings
    app.state.session_manager = SessionManager("local-test-secret-for-session-signing")
    app.state.suite_sessions = SimpleNamespace(
        read=lambda *args: ["fixer", "/"], is_revoked=lambda *args: False,
        issue=lambda *args: "local-handoff",
    )
    plan = {"plan":"free"}
    app.state.entitlements = SimpleNamespace(account_snapshot=lambda subject: plan)
    token, _ = app.state.session_manager.issue(owner, terms_version=settings.terms_version)
    monkeypatch.setattr(translation_routes, "ticket", lambda *args: "local-ticket")
    with TestClient(app, base_url="https://notepreso.com", cookies={COOKIE_NAME:token}) as client:
        for path in (
            "/auth/suite/connect?product=fixer&state=" + state,
            "/auth/translation/connect?state=" + state,
        ):
            response = client.get(path, follow_redirects=False)
            assert response.status_code == 303
            assert response.headers["location"] == pricing
        response = client.get("https://fixer.notepreso.com/_notepreso/fixer", follow_redirects=False)
        assert response.headers["location"] == pricing
        plan["plan"] = "pro"
        assert client.get("https://fixer.notepreso.com/_notepreso/fixer").status_code == 200
        assert client.get("/auth/translation/connect?state=" + state, follow_redirects=False).headers["location"].endswith("#ticket=local-ticket")
        assert client.get("/auth/suite/connect?product=fixer&state=" + state, follow_redirects=False).headers["location"].startswith("https://fixer.notepreso.com/auth/suite/return")

def test_fixer_repairs_or_reports_on_damaged_pptx(service, presentation, monkeypatch):
    client, headers, _, _, quota = service
    monkeypatch.setattr("app.api.deck_tools.render_fix_preview", lambda *args: [])
    base = "/api/v1/deck-tools/fix/jobs/"
    start = presentation.find(b"PK\x01\x02")
    assert start > 0
    cases = [(presentation[:start], "repair"), (b"BAD!" + presentation[4:start], "inspection"), (b"random bytes", None)]
    for content, mode in cases:
        url = base + str(uuid4())
        response = client.post(url, files=files_for(content), data={"fix_mode":"repair"}, headers=headers)
        assert response.status_code == 202
        record = wait_for_job(client, url)
        if mode:
            assert record["status"] == "completed" and record["mode"] == mode, record
            response = client.get(url + "/download")
            output = Presentation(io.BytesIO(response.content))
        if mode == "repair":
            assert output.slides[0].notes_slide.notes_text_frame.text == "Final sales were confirmed."
        elif mode == "inspection":
            assert "inspection.pptx" in response.headers["content-disposition"]
            assert "no recovered slides" in output.slides[0].placeholders[1].text
        else:
            assert record["status"] == "failed"
            assert "readable parts" in record["error"]
    assert quota.used == 0
