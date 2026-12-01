from __future__ import annotations

import logging
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from json import dumps
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from threading import BoundedSemaphore
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import ValidationError

from app.api.routes import _owned_job, _reject_cross_site_browser_request, _require_api_access
from app.api.suite_routes import FIXER, PRESENTATION, host_product
from app.core.entitlements import PlanLimitError
from app.core.security import UploadValidationError, validate_pptx_package
from app.domain.models import Language, OpenAIModel, PresentationDeck
from app.services.chat import JobChatService
from app.services.deck_ai import DeckAIError
from app.services import deck_tasks
from app.services.deck_update import update_deck
from app.services.document_extract import DocumentError, MAX_BYTES
from app.services.ppt_editor import PPTX_TYPE, EditError, EditedDeck
from app.services.ppt_fixer import FormatEdit, fix_deck
from app.services.qa_prep import Questions, prepare_questions, slide_context
from app.services.update_attachment import attachment_text

router = APIRouter(prefix="/api/v1/deck-tools", tags=["deck tools"])
logger = logging.getLogger(__name__)
QAModel = Literal[OpenAIModel.gpt_6_luna, OpenAIModel.gpt_6_1_terra]

# One deck-tool operation per app process to bound peak memory and temporary files.
_slots = BoundedSemaphore(1)


@contextmanager
def deck_slot():
    if not _slots.acquire(blocking=False):
        raise HTTPException(429, "Deck tools are busy. Please try again shortly.")
    try:
        yield
    finally:
        _slots.release()


def tool_origin(request: Request, kind: str) -> None:
    product = host_product(request)
    if product:
        if (product, kind) not in {("updater", "update"), ("fixer", "fix")}:
            raise HTTPException(404)
        expected = PRESENTATION if product == "updater" else FIXER
        if request.headers.get("origin") not in (None, expected):
            raise HTTPException(403, "Origin is not allowed.")
        return
    _reject_cross_site_browser_request(request)


def access(request: Request, kind: str):
    tool_origin(request, kind)
    identity = _require_api_access(request, mutate=True)
    service = request.app.state.chat_service
    if not service or service.client is None:
        raise HTTPException(503, "Deck AI is temporarily unavailable.")
    return identity.owner_key, service.client, service.settings.openai_chat_model


@contextmanager
def ai_usage(request: Request, owner: str):
    entitlements = request.app.state.entitlements
    try:
        entitlements.reserve_chat_message(owner)
    except PlanLimitError as exc:
        raise HTTPException(402, str(exc)) from None
    try:
        yield
    except Exception as exc:
        try:
            entitlements.release_chat_message(owner)
        except Exception:
            logger.exception("deck_tools_quota_release_failed")
        if isinstance(exc, DeckAIError):
            raise HTTPException(502, str(exc)) from None
        raise


@contextmanager
def uploaded_pptx(request: Request, upload: UploadFile):
    settings = request.app.state.settings
    if Path(upload.filename or "").suffix.lower() != ".pptx":
        raise HTTPException(422, "Choose a .pptx file to continue.")
    limit = min(settings.max_upload_bytes, 30 * 1024 * 1024)
    if upload.size is not None and upload.size > limit:
        raise HTTPException(413, f"Choose a PPTX up to {limit // (1024 * 1024)} MB.")
    with TemporaryDirectory(prefix="notepreso-deck-") as directory:
        path = Path(directory) / "input.pptx"
        with path.open("wb") as target:
            remaining = limit
            while chunk := upload.file.read(min(1024 * 1024, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    raise HTTPException(413, f"Choose a PPTX up to {limit // (1024 * 1024)} MB.")
                target.write(chunk)
        try:
            validate_pptx_package(
                path,
                max_entries=settings.max_zip_entries,
                max_uncompressed_bytes=min(settings.max_uncompressed_bytes, 150 * 1024 * 1024),
            )
        except UploadValidationError as exc:
            raise HTTPException(422, str(exc)) from None
        yield path


def parse_deck(request: Request, path: Path) -> tuple[PresentationDeck, dict[int, str]]:
    try:
        return request.app.state.parser.parse_with_notes(path)
    except Exception:
        raise HTTPException(422, "This PowerPoint could not be read. Save it as a new PPTX and try again.") from None


def qa_context(request: Request, path: Path | None = None, job_id: UUID | None = None):
    if job_id is not None:
        job = _owned_job(request, str(job_id))
        path = Path(job.input_path)
        if not path.is_file():
            raise HTTPException(404, "This PowerPoint has expired. Choose it again.")
        metadata = path.parent / "presentation.json"
        try:
            deck = PresentationDeck.model_validate_json(metadata.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            deck, notes = parse_deck(request, path)
        else:
            notes = {}
        notes.update(JobChatService._checkpoint_notes(path.parent))
    else:
        deck, notes = parse_deck(request, path)
    context = slide_context(deck, notes)
    if not context:
        raise HTTPException(422, "The deck needs selectable slide text or speaker notes.")
    return context


@router.post("/qa", response_model=Questions)
def qa(
    request: Request,
    file: UploadFile | None = File(None),
    job_id: UUID | None = Form(None),
    language: Language | None = Form(None),
    model: QAModel | None = Form(None),
):
    owner, client, default_model = access(request, "qa")
    if (file is None) == (job_id is None):
        raise HTTPException(422, "Select one PowerPoint to prepare questions.")
    with deck_slot():
        if job_id is not None:
            context = qa_context(request, job_id=job_id)
        else:
            with uploaded_pptx(request, file) as path:
                context = qa_context(request, path)
        with ai_usage(request, owner):
            return prepare_questions(client, model or default_model, context, language)


def edited_response(result: EditedDeck) -> StreamingResponse:

    boundary = uuid4().hex
    report = dumps({"items": result.changes, "total": result.total_changes}, ensure_ascii=False)

    def stream():
        try:
            yield (
                f'--{boundary}\r\nContent-Disposition: form-data; name="comparison"\r\n\r\n'
                f'{report}\r\n--{boundary}\r\nContent-Disposition: form-data; '
                f'name="powerpoint"; filename="updated.pptx"\r\nContent-Type: {PPTX_TYPE}\r\n\r\n'
            ).encode()
            while chunk := result.file.read(256 * 1024):
                yield chunk
            yield f"\r\n--{boundary}--\r\n".encode()
        finally:
            result.file.close()

    return StreamingResponse(stream(), media_type=f"multipart/form-data; boundary={boundary}")


@router.post("/fix")
def fix(
    request: Request,
    file: UploadFile = File(...),
    instruction: str = Form(..., min_length=1, max_length=2000),
):
    owner, client, model = access(request, "fix")
    if not instruction.strip():
        raise HTTPException(422, "Describe the formatting change you want.")
    with deck_slot(), uploaded_pptx(request, file) as path:
        try:
            with ai_usage(request, owner):
                result = fix_deck(path, client=client, model=model, instruction=instruction.strip())
        except EditError as exc:
            raise HTTPException(422, str(exc)) from None
    return edited_response(result)


@router.post("/update")
def update(
    request: Request,
    file: UploadFile = File(...),
    instruction: str = Form(..., min_length=1, max_length=2000),
    language: Language | None = Form(None),
    attachment: UploadFile | None = File(None),
):
    owner, client, model = access(request, "update")
    if not instruction.strip():
        raise HTTPException(422, "Describe the update you want.")
    with deck_slot(), uploaded_pptx(request, file) as path:
        try:
            text = attachment_text(attachment.filename or "", attachment.file.read(MAX_BYTES + 1)) if attachment else None
            with ai_usage(request, owner):
                result = update_deck(path, client=client, model=model, instruction=instruction.strip(),
                                     language=language, attachment=text)
        except (DocumentError, EditError) as exc:
            raise HTTPException(422, str(exc)) from None
    return edited_response(result)

Tool = Literal["qa", "fix", "update"]
_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="deck-tools")


def requested_slides(value: str) -> list[int]:
    if not value.strip():
        return []
    slides = set()
    for part in value.split(","):
        match = re.fullmatch(r"\s*(\d{1,3})(?:\s*-\s*(\d{1,3}))?\s*", part)
        if not match:
            raise HTTPException(422, "Use slide numbers like 1, 3–5 (type a hyphen for ranges).")
        first = int(match[1])
        last = int(match[2] or first)
        if not 1 <= first <= last <= 250:
            raise HTTPException(422, "Enter slide numbers between 1 and 250.")
        slides.update(range(first, last + 1))
    return sorted(slides)


def finish_task(request: Request, owner: str, path: Path, record: dict, options: dict) -> None:
    try:
        service = request.app.state.chat_service
        needs_ai = record["kind"] != "fix" or bool(options["instruction"])
        if needs_ai and (not service or service.client is None):
            raise HTTPException(503, "Deck AI is temporarily unavailable.")
        source_id = options["job_id"]
        path_to_deck = path / "input.pptx"
        kind = record["kind"]
        if kind == "qa":
            context = qa_context(request, path_to_deck, source_id)
            with ai_usage(request, owner):
                result = prepare_questions(
                    service.client, record.get("model") or service.settings.openai_chat_model, context, options["language"],
                    audience=options["audience"], count=options["count"], focus=options["focus"],
                )
            record["questions"] = result.model_dump()["items"]
        else:
            if kind == "fix":
                if needs_ai:
                    with ai_usage(request, owner):
                        edited = fix_deck(
                            path_to_deck, client=service.client, model=service.settings.openai_chat_model,
                            instruction=options["instruction"], formatting=options["formatting"],
                        )
                else:
                    edited = fix_deck(
                        path_to_deck, client=None, model="", instruction="", formatting=options["formatting"],
                    )
            else:
                attachment = path / "attachment"
                text = attachment_text(options["attachment_name"], attachment.read_bytes()) if attachment.exists() else None
                with ai_usage(request, owner):
                    edited = update_deck(
                        path_to_deck, client=service.client, model=service.settings.openai_chat_model,
                        instruction=options["instruction"], language=options["language"], attachment=text,
                    )
            with edited.file, (path / "result.pptx").open("wb") as output:
                shutil.copyfileobj(edited.file, output, length=256 * 1024)
            record["comparison"] = {"items": edited.changes, "total": edited.total_changes}
        record["status"] = "completed"
    except (HTTPException, EditError, DocumentError) as exc:
        record.update(status="failed", error=exc.detail if isinstance(exc, HTTPException) else str(exc))
    except Exception as exc:
        logger.error("deck_task_failed id=%s kind=%s type=%s", record["id"], record["kind"], type(exc).__name__)
        record.update(status="failed", error="This job could not finish. Try submitting it again.")
    finally:
        try:
            (path / "input.pptx").unlink(missing_ok=True)
            (path / "attachment").unlink(missing_ok=True)
            if record["status"] != "completed":
                (path / "result.pptx").unlink(missing_ok=True)
            record["updated"] = time.time()
            deck_tasks.save(path, record)
        finally:
            _slots.release()


@router.post("/{kind}/jobs/{task_id}", status_code=202)
def start_task(
    request: Request, kind: Tool, task_id: UUID,
    file: UploadFile | None = File(None), job_id: UUID | None = Form(None),
    instruction: str = Form("", max_length=2000), language: Language | None = Form(None),
    attachment: UploadFile | None = File(None),
    audience: Literal["general", "technical", "executive", "classroom"] = Form("general"),
    count: int = Form(5, ge=3, le=8), focus: str = Form("", max_length=240),
    model: QAModel | None = Form(None),
    scope: Literal["all", "titles", "body"] = Form("all"),
    slides: str = Form("", max_length=120), font: str | None = Form(None),
    size: float | None = Form(None),
    alignment: Literal["left", "center", "right", "justify"] | None = Form(None),
):
    tool_origin(request, kind)
    identity = _require_api_access(request, mutate=True)
    owner = identity.owner_key
    path = deck_tasks.task_path(request.app.state.settings.storage_dir, owner, task_id)
    existing = deck_tasks.read(path)
    if existing:
        if existing["kind"] != kind:
            raise HTTPException(409, "This job identifier is already in use.")
        return existing
    if (file is None) == (job_id is None) or (kind != "qa" and job_id is not None):
        raise HTTPException(422, "Choose one PowerPoint to continue.")
    if attachment and kind != "update":
        raise HTTPException(422, "Attachments are supported in Deck Update.")
    if model and kind != "qa":
        raise HTTPException(422, "Model selection is supported in Q&A Prep.")
    instruction = instruction.strip()
    formatting = None
    if kind == "fix":
        selected_slides = requested_slides(slides)
        if font or size is not None or alignment:
            try:
                formatting = FormatEdit(scope=scope, slides=selected_slides, font=font, size=size, alignment=alignment)
            except ValidationError:
                raise HTTPException(422, "Choose a valid font, size, and alignment.") from None
        elif scope != "all" or selected_slides:
            raise HTTPException(422, "Choose a font, size, or alignment to apply to that selection.")
        if not instruction and not formatting:
            raise HTTPException(422, "Choose a formatting change or enter an instruction.")
    if kind == "update" and not instruction:
        raise HTTPException(422, "Describe the update you want.")
    source_job = _owned_job(request, str(job_id)) if job_id is not None else None
    if not _slots.acquire(blocking=False):
        raise HTTPException(429, "Another deck job is processing. Try again shortly.")
    created = False
    try:
        if not deck_tasks.available(path):
            raise HTTPException(503, "Deck tools are temporarily at capacity. Try again later.")
        try:
            path.mkdir(parents=True, mode=0o700)
            created = True
        except FileExistsError:
            raise HTTPException(409, "This submission already exists. Check its status.") from None
        if file is not None:
            with uploaded_pptx(request, file) as staged:
                shutil.move(staged, path / "input.pptx")
        if attachment is not None:
            data = attachment.file.read(MAX_BYTES + 1)
            if not data or len(data) > MAX_BYTES:
                raise HTTPException(413, "Choose a non-empty attachment up to 10 MB.")
            (path / "attachment").write_bytes(data)
        record = {
            "id": str(task_id), "kind": kind, "status": "processing",
            "filename": Path(file.filename or "presentation.pptx").name if file else source_job.original_filename,
            "updated": time.time(),
        }
        if kind == "qa":
            record["model"] = model or request.app.state.settings.openai_chat_model
        deck_tasks.save(path, record)
        options = dict(
            job_id=job_id, instruction=instruction, language=language, formatting=formatting,
            attachment_name=(attachment.filename or "") if attachment else "",
            audience=audience, count=count, focus=focus.strip(),
        )
        _worker.submit(finish_task, request, owner, path, record.copy(), options)
    except BaseException:
        if created:
            shutil.rmtree(path, ignore_errors=True)
        _slots.release()
        raise
    return record


def owned_task(request: Request, kind: Tool, task_id: UUID):
    tool_origin(request, kind)
    owner = _require_api_access(request).owner_key
    path = deck_tasks.task_path(request.app.state.settings.storage_dir, owner, task_id)
    record = deck_tasks.read(path)
    if not record or record["kind"] != kind:
        raise HTTPException(404, "This job was not found or has expired.")
    return path, record


@router.get("/qa/jobs")
def recent_qa_tasks(request: Request, offset: int = Query(0, ge=0)):
    tool_origin(request, "qa")
    owner = _require_api_access(request).owner_key
    jobs, has_more = deck_tasks.recent_qa(request.app.state.settings.storage_dir, owner, offset=offset, limit=25)
    return JSONResponse({"jobs": jobs, "has_more": has_more}, headers={"Cache-Control": "private, no-store"})


@router.get("/{kind}/jobs/{task_id}")
def task_status(request: Request, kind: Tool, task_id: UUID):
    return owned_task(request, kind, task_id)[1]


@router.get("/{kind}/jobs/{task_id}/download")
def task_download(request: Request, kind: Tool, task_id: UUID):
    path, record = owned_task(request, kind, task_id)
    if kind == "qa":
        if record["status"] != "completed" or not record.get("questions"):
            raise HTTPException(404, "The Q&A result is not ready.")
        filename = Path(record["filename"]).stem + "-qa.txt"
        lines = ["NotePreso Q&A Prep", record["filename"]]
        if record.get("model"):
            lines.append("Model: " + record["model"])
        for index, item in enumerate(record["questions"], 1):
            lines.extend(("", f"{index}. {item['question']}", item["answer"]))
            if item["slides"]:
                lines.append("Slides: " + ", ".join(map(str, item["slides"])))
        return PlainTextResponse("\n".join(lines) + "\n", headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": 'attachment; filename="questions.txt"; filename*=UTF-8\'\'' + quote(filename, safe=""),
        })
    output = path / "result.pptx"
    if record["status"] != "completed" or not output.is_file():
        raise HTTPException(404, "The result is not available.")
    filename = Path(record["filename"]).stem
    suffix = "formatted" if kind == "fix" else "updated"
    return FileResponse(output, media_type=PPTX_TYPE, filename=f"{filename}-{suffix}.pptx")
