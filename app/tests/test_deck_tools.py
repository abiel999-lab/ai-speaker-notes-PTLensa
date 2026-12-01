import io
import json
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
from xlsxwriter import Workbook

from app.api.deck_tools import router
from app.core.auth import COOKIE_NAME, SessionManager
from app.core.config import Settings
from app.core.entitlements import PlanLimitError
from app.services.ppt_editor import PPTX_TYPE
from app.services.ppt_parser import PptxParser
from app.services.update_attachment import attachment_text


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

    def reserve_chat_message(self, owner):
        assert owner == "alice"
        if self.blocked:
            raise PlanLimitError("Quota spent.", code="chat_quota_exhausted")
        self.used += 1

    def release_chat_message(self, owner):
        assert owner == "alice"
        self.used -= 1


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
