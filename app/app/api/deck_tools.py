from __future__ import annotations

import logging
import re
import shutil
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from json import dumps, loads
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import Literal
from threading import Lock
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import ValidationError

from app.api.routes import _owned_job, _reject_cross_site_browser_request, _require_api_access
from app.api.suite_routes import FIXER, PRESENTATION, UPDATE_DRAFT, host_product
from app.core.entitlements import PlanLimitError
from app.core.execution_lock import execution_lock
from app.core.model_policy import PRO_MODELS, credits_for_slides
from app.core.security import UploadValidationError, validate_pptx_package
from app.domain.models import Language, OpenAIModel, PresentationDeck
from app.services.chat import JobChatService
from app.services.deck_ai import DeckAIError, DeckAITransientError
from app.services import deck_tasks
from app.services.deck_update import update_deck
from app.services.document_extract import DocumentError
from app.services.ppt_editor import PPTX_TYPE, EditError, EditedDeck, open_deck
from app.services.ppt_fixer import FormatEdit, fix_deck, improve_deck
from app.services.ppt_normalizer import PowerPointNormalizationError, PowerPointNormalizer, write_recovery_report
from app.services.ppt_renderer import LibreOfficeSlideRenderer
from app.services.qa_prep import Questions, prepare_questions, slide_context
from app.services.update_attachment import UPDATE_ATTACHMENT_BYTES, attachment_text

router = APIRouter(prefix="/api/v1/deck-tools", tags=["deck tools"])
logger = logging.getLogger(__name__)
QAModel = Literal[OpenAIModel.gpt_6_luna, OpenAIModel.gpt_6_1_terra, OpenAIModel.gpt_6_2_sol]

@contextmanager
def deck_slot(request: Request, *, staging: bool = False):
    root = request.app.state.settings.storage_dir / "_deck_tasks"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with execution_lock(root / ("submit.lock" if staging else "worker.lock"), wait=staging) as acquired:
        if not acquired:
            raise HTTPException(429, "Deck tools are busy. Please try again shortly.")
        yield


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


def tool_identity(request: Request, kind: str, *, mutate: bool = False):
    tool_origin(request, kind)
    identity = _require_api_access(request, mutate=mutate)
    if kind == "fix" and request.app.state.settings.auth_enabled:
        if request.app.state.entitlements.account_snapshot(identity.owner_key)["plan"] != "pro":
            raise HTTPException(402, "PPT Fixer requires an active Pro subscription.")
    return identity


def access(request: Request, kind: str):
    identity = tool_identity(request, kind, mutate=True)
    service = request.app.state.chat_service
    if not service or service.client is None:
        raise HTTPException(503, "Deck AI is temporarily unavailable.")
    return identity.owner_key, service.client, service.settings.openai_chat_model


def reserve_ai_usage(entitlements, owner: str, **kwargs):
    try:
        entitlements.reserve_chat_message(owner, **kwargs)
    except PlanLimitError as exc:
        raise HTTPException(402, str(exc)) from None


@contextmanager
def ai_usage(request: Request, owner: str):
    entitlements = request.app.state.entitlements
    reserve_ai_usage(entitlements, owner)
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
def uploaded_pptx(request: Request, upload: UploadFile, *, repair: bool = False, update: bool = False):
    settings = request.app.state.settings
    suffix = Path(upload.filename or "").suffix.lower()
    if suffix != ".pptx" and not (repair and suffix == ".ppt"):
        raise HTTPException(422, "Choose a .pptx file to continue.")
    limit = min(settings.max_upload_bytes, (50 if update else 30) * 1024 * 1024)
    if upload.size is not None and upload.size > limit:
        raise HTTPException(413, f"Choose a PPTX up to {limit // (1024 * 1024)} MB.")
    with TemporaryDirectory(prefix="notepreso-deck-") as directory:
        path = Path(directory) / ("input" + suffix)
        with path.open("wb") as target:
            remaining = limit
            while chunk := upload.file.read(min(1024 * 1024, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    raise HTTPException(413, f"Choose a PPTX up to {limit // (1024 * 1024)} MB.")
                target.write(chunk)
        try:
            if suffix == ".ppt":
                with path.open("rb") as source:
                    if source.read(8) != bytes.fromhex("D0CF11E0A1B11AE1"):
                        raise UploadValidationError("This is not a readable legacy PowerPoint file.")
                yield path
                return
            if repair and not zipfile.is_zipfile(path):
                yield path
                return
            validate_pptx_package(
                path,
                max_entries=settings.max_zip_entries,
                max_uncompressed_bytes=min(settings.max_uncompressed_bytes, 150 * 1024 * 1024),
                allow_missing_root_relationship=repair,
            )
        except UploadValidationError as exc:
            raise HTTPException(422, str(exc)) from None
        yield path


def parse_deck(state, path: Path) -> tuple[PresentationDeck, dict[int, str]]:
    try:
        return state.parser.parse_with_notes(path)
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
            deck, notes = parse_deck(request.app.state, path)
        else:
            notes = {}
        notes.update(JobChatService._checkpoint_notes(path.parent))
    else:
        deck, notes = parse_deck(request.app.state, path)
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
    if model in PRO_MODELS and request.app.state.settings.auth_enabled:
        if request.app.state.entitlements.account_snapshot(owner)["plan"] != "pro":
            raise HTTPException(402, "Terra and Sol require an active Pro account.")
    if (file is None) == (job_id is None):
        raise HTTPException(422, "Select one PowerPoint to prepare questions.")
    with deck_slot(request):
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
    with deck_slot(request), uploaded_pptx(request, file) as path:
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
    with deck_slot(request), uploaded_pptx(request, file, update=True) as path:
        try:
            text = attachment_text(attachment.filename or "", attachment.file.read(UPDATE_ATTACHMENT_BYTES + 1)) if attachment else None
            with ai_usage(request, owner):
                result = update_deck(path, client=client, model=model, instruction=instruction.strip(),
                                     language=language, attachment=text)
        except (DocumentError, EditError) as exc:
            raise HTTPException(422, str(exc)) from None
    return edited_response(result)

Tool = Literal["qa", "fix", "update"]
FixMode = Literal["improve", "format", "repair"]
_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="deck-tools")
_scheduled = Lock()
_AI_RETRY_DELAYS = (15, 60)


def task_usage_key(path):
    return f"deck:{path.parent.name}:{path.name}"


def public_task(record):
    private = {"failure", "usage", "attempts", "resumable", "submitted", "retry_at"}
    return {key: value for key, value in record.items() if key not in private}


def reserve_deck_credits(state, owner, path, record, count):
    record["usage"] = "slides"
    deck_tasks.save(path, record)
    try:
        state.entitlements.reserve_slide_credits(
            owner, credits=credits_for_slides(record["model"], count), job_id=record["id"],
            idempotency_key=task_usage_key(path),
            metadata={"tool": {"fix": "ppt_fixer", "update": "deck_update"}[record["kind"]],
                      "model": record["model"], "slides": count},
        )
    except PlanLimitError as exc:
        raise HTTPException(402, str(exc)) from None


def reserve_task_message(state, owner, path, record):
    record["usage"] = "message"
    deck_tasks.save(path, record)
    reserve_ai_usage(state.entitlements, owner, request_id=task_usage_key(path))


def save_output(edited, output):
    working = output.with_suffix(".working.pptx")
    try:
        with edited.file, working.open("wb") as target:
            shutil.copyfileobj(edited.file, target, length=256 * 1024)
        working.replace(output)
    finally:
        working.unlink(missing_ok=True)


def save_validated_deck_result(settings, path, record):
    output = path / "result.pptx"
    validate_pptx_package(output, max_entries=settings.max_zip_entries,
                          max_uncompressed_bytes=settings.max_uncompressed_bytes)
    record["output_validated"] = True
    deck_tasks.save(path, record)


def render_fix_preview(settings, source, output, numbers):
    # Render a static sample. PowerPoint animations remain in the editable download.
    renderer = LibreOfficeSlideRenderer(settings.libreoffice_bin, dpi=72, isolated=True)
    if not renderer.available():
        return []
    preview = {}
    remaining = 16 * 1024 * 1024
    for side, file in (("after", output), ("before", source)):
        if file is None or file.suffix != ".pptx":
            continue
        try:
            with TemporaryDirectory(prefix="notepreso-fix-preview-") as directory:
                for number, image in renderer.render(file, Path(directory), slide_numbers=set(numbers)).items():
                    size = image.stat().st_size
                    if size <= remaining:
                        shutil.move(image, output.parent / f"preview-{side}-{number}.png")
                        preview.setdefault(number, []).append(side)
                        remaining -= size
        except Exception as exc:
            logger.info("fix_preview_unavailable side=%s type=%s", side, type(exc).__name__)
    return [{"slide": number, "before": "before" in sides, "after": "after" in sides}
            for number, sides in sorted(preview.items()) if "after" in sides]


def save_progress(path, record, message, done=None, total=None):
    record.update(message=message, progress=round(100 * done / total) if total else None, updated=time.time())
    deck_tasks.save(path, record)


def process_fix(state, owner, path, record, options, service, complete):
    mode = options["fix_mode"]
    source = path / options["input_name"]
    output = path / "result.pptx"
    settings = state.settings

    def progress(message, done=None, total=None):
        save_progress(path, record, message, done, total)

    if mode == "repair":
        progress("Repairing the PowerPoint package…")
        try:
            def validate_rebuilt(rebuilt):
                validate_pptx_package(rebuilt, max_entries=settings.max_zip_entries,
                                      max_uncompressed_bytes=min(settings.max_uncompressed_bytes, 150 * 1024 * 1024))

            PowerPointNormalizer(libreoffice_bin=settings.libreoffice_bin, timeout_seconds=100).recover(
                source, output, validate_package=validate_rebuilt,
            )
            validate_pptx_package(output, max_entries=settings.max_zip_entries,
                                  max_uncompressed_bytes=min(settings.max_uncompressed_bytes, 150 * 1024 * 1024))
            if output.stat().st_size > 40 * 1024 * 1024:
                raise EditError("The repaired PowerPoint exceeds the 40 MB download limit.")
            numbers = list(range(1, len(open_deck(output).slides) + 1))
        except (PowerPointNormalizationError, UploadValidationError) as exc:
            if not write_recovery_report(source, output):
                detail = str(exc) if isinstance(exc, PowerPointNormalizationError) and not zipfile.is_zipfile(source) else (
                    "This PowerPoint could not be recovered. Try a backup or a fresh export."
                )
                raise EditError(detail) from None
            record["mode"] = "inspection"
            numbers = [1]
        comparison = {"items": [], "total": 0}
    else:
        if mode == "improve":
            deck = open_deck(source)
            numbers = options["slides"] or list(range(1, len(deck.slides) + 1))
            if numbers[-1] > len(deck.slides):
                raise EditError("The selected range extends past the last slide.")
            progress("Improving selected slides…", 0, len(numbers))
            reserve_deck_credits(state, owner, path, record, len(numbers))
            edited = improve_deck(
                deck, client=service.client, model=record["model"], instruction=options["instruction"],
                slides=numbers, formatting=options["formatting"], complete=complete,
                progress=lambda done, total: progress(f"Improved {done} of {total} selected slides.", done, total),
            )
            save_output(edited, output)
        elif options["instruction"]:
            reserve_task_message(state, owner, path, record)
            edited = fix_deck(source, client=service.client, model=service.settings.openai_chat_model,
                              instruction=options["instruction"], formatting=options["formatting"], complete=complete)
            save_output(edited, output)
        else:
            edited = fix_deck(source, client=None, model="", instruction="", formatting=options["formatting"])
            save_output(edited, output)
        comparison = {"items": edited.changes, "total": edited.total_changes}
        numbers = sorted({item["slide"] for item in edited.changes})
    record["comparison"] = comparison
    save_validated_deck_result(settings, path, record)
    progress("Preparing the slide comparison…")
    if mode is not None:
        record["preview"] = render_fix_preview(settings, None if record.get("mode") == "inspection" else source, output, numbers[:12])
        record["preview_total"] = len(numbers)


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


def slide_credit_quote(request: Request, owner: str, model: QAModel, count: int) -> dict:
    snapshot = request.app.state.entitlements.account_snapshot(owner)
    if snapshot["plan"] != "pro" and request.app.state.settings.auth_enabled:
        raise HTTPException(402, "An active Pro plan is required for this AI tool.")
    required = credits_for_slides(model, count)
    return {
        "slides": count,
        "required_credits": required,
        "available_credits": int(snapshot.get("credits", {}).get("total") or 0),
    }


def checked_slide_count(path: Path, selected: list[int]) -> int:
    try:
        count = len(open_deck(path).slides)
    except EditError as exc:
        raise HTTPException(422, str(exc)) from None
    if selected and selected[-1] > count:
        raise HTTPException(422, "The selected range extends past the last slide.")
    return len(selected) if selected else count


@router.post("/fix/preflight")
def quote_fixer(
    request: Request, file: UploadFile = File(...),
):
    owner = tool_identity(request, "fix", mutate=True).owner_key
    with deck_slot(request, staging=True), uploaded_pptx(request, file) as source:
        count = checked_slide_count(source, [])
    result = slide_credit_quote(request, owner, OpenAIModel.gpt_6_luna, count)
    result["rates"] = {
        model.value: credits_for_slides(model, 1)
        for model in (OpenAIModel.gpt_6_luna, OpenAIModel.gpt_6_1_terra, OpenAIModel.gpt_6_2_sol)
    }
    return JSONResponse(result, headers={"Cache-Control": "private, no-store"})


@router.get("/update/credits")
def quote_update(
    request: Request, model: QAModel,
    max_new_slides: int = Query(ge=1, le=249),
):
    owner = tool_identity(request, "update").owner_key
    return JSONResponse(
        slide_credit_quote(request, owner, model, max_new_slides),
        headers={"Cache-Control": "private, no-store"},
    )


def require_slide_balance(quote: dict) -> None:
    required = quote["required_credits"]
    available = quote["available_credits"]
    if required > available:
        raise HTTPException(402, {
            "code": "slide_credits_insufficient",
            "message": f"This job needs {required} AI Credits, but only {available} are available.",
            "required_credits": required,
            "available_credits": available,
            "shortfall_credits": required - available,
        })


def finish_task(state, owner: str, path: Path, record: dict, options: dict) -> None:
    stage = "setup"
    complete = deck_tasks.checkpointed_generation(path)
    try:
        service = state.chat_service
        needs_ai = record["kind"] != "fix" or options["fix_mode"] == "improve" or (
            options["fix_mode"] != "repair" and bool(options["instruction"])
        )
        if needs_ai and (not service or service.client is None):
            raise HTTPException(503, "Deck AI is temporarily unavailable.")
        path_to_deck = path / options["input_name"]
        kind = record["kind"]
        if kind == "qa":
            stage = "read_slides"
            context = options["context"]
            if context is None:
                deck, notes = parse_deck(state, path_to_deck)
                context = slide_context(deck, notes)
                if not context:
                    raise HTTPException(422, "The deck needs selectable slide text or speaker notes.")
            stage = "prepare_questions"
            reserve_task_message(state, owner, path, record)
            result = prepare_questions(
                service.client, record["model"], context, options["language"],
                audience=options["audience"], count=options["count"], focus=options["focus"], complete=complete,
            )
            record["questions"] = result.model_dump()["items"]
        elif kind == "fix":
            stage = "repair" if options["fix_mode"] == "repair" else "edit_slides"
            process_fix(state, owner, path, record, options, service, complete)
        else:
            def progress(message, done=None, total=None):
                save_progress(path, record, message, done, total)

            names = options["attachment_names"]
            sources = []
            for index, name in enumerate(names):
                stage = "read_references"
                progress(f"Reading reference {index + 1} of {len(names)}…")
                heading = f"Reference {index + 1}: {name}\n" if len(names) > 1 else ""
                sources.append(heading + attachment_text(name, (path / f"attachment-{index}").read_bytes()))
            budget = 24_000 // max(1, len(sources))
            excerpt = "\n\n".join(source[:budget] for source in sources)
            modern = bool(record.get("model"))
            stage = "edit_slides"
            if not modern:
                reserve_task_message(state, owner, path, record)
            edited = update_deck(
                path_to_deck, client=service.client, model=record.get("model") or service.settings.openai_chat_model,
                instruction=options["instruction"], language=options["language"],
                attachment="\n\n".join(sources) or None, attachment_excerpt=excerpt or None,
                append_only=modern, progress=progress, complete=complete,
                image_model=service.settings.openai_deck_image_model if modern and options["generate_images"] else None,
                max_new_slides=options["max_new_slides"],
                exact_new_slides=options["exact_new_slides"],
                charge=lambda count: reserve_deck_credits(state, owner, path, record, count),
            )
            save_output(edited, path / "result.pptx")
            record["comparison"] = {"items": edited.changes, "total": edited.total_changes}
            record["warnings"] = edited.warnings
            save_validated_deck_result(state.settings, path, record)
            if modern:
                stage = "render_preview"
                progress("Rendering your new PowerPoint slides…")
                numbers = sorted({item["slide"] for item in edited.changes})
                record["preview"] = render_fix_preview(state.settings, None, path / "result.pptx", numbers[:12])
                record["preview_total"] = edited.total_changes
    except Exception as exc:
        if record.get("output_validated"):
            logger.warning("deck_preview_skipped id=%s type=%s", record["id"], type(exc).__name__)
            return
        if isinstance(exc, DeckAITransientError) and record["attempts"] <= len(_AI_RETRY_DELAYS):
            record["retry_at"] = time.time() + _AI_RETRY_DELAYS[record["attempts"] - 1]
            save_progress(path, record, "AI is temporarily unavailable. This saved job will retry automatically.")
            return
        category = "INTERNAL_ERROR"
        http_status = None
        if isinstance(exc, HTTPException):
            error = exc.detail.get("message", "The job could not finish.") if isinstance(exc.detail, dict) else exc.detail
            category, http_status = "HTTP_ERROR", exc.status_code
        elif isinstance(exc, (EditError, DocumentError, DeckAIError)):
            if isinstance(exc, DeckAIError):
                category = "AI_REQUEST"
            elif isinstance(exc, DocumentError):
                category = "REFERENCE_READ"
            else:
                category = "SLIDE_EDIT"
            error = str(exc)
        else:
            error = "This job could not finish. Try submitting it again."
        record.update(error=error, failure={
            "category": category, "http_status": http_status, "stage": stage,
        })
        deck_tasks.save(path, record)
        logger.warning("deck_task_failed id=%s kind=%s stage=%s category=%s http_status=%s type=%s",
                       record["id"], record["kind"], stage, category, http_status, type(exc).__name__)


def run_task(state, path, record):
    options = loads((path / "options.json").read_bytes())
    owner = options.pop("owner")
    if deck_tasks.task_path(state.settings.storage_dir, owner, UUID(record["id"])) != path:
        raise ValueError("Invalid deck task owner or identifier.")
    if options["formatting"] is not None:
        options["formatting"] = FormatEdit.model_validate(options["formatting"])
    if record.get("output_validated") and (path / "result.pptx").is_file():
        record["message"] = "PowerPoint recovered. Preview may be unavailable."
    elif "failure" not in record:
        record.pop("output_validated", None)
        record.pop("retry_at", None)
        if record.get("attempts", 0) >= deck_tasks.MAX_ATTEMPTS:
            record.update(error="The job was interrupted several times. Submit it again to retry.",
                          failure={"category": "INTERRUPTED", "stage": "recovery"})
        else:
            record["attempts"] = record.get("attempts", 0) + 1
            save_progress(path, record, "Resuming your job…" if record["attempts"] > 1 else "Starting your job…")
            finish_task(state, owner, path, record, options)
            if record.get("retry_at") is not None:
                return
    if "failure" in record:
        key = task_usage_key(path)
        if record.get("usage") == "slides":
            try:
                state.entitlements.refund_slide_credits(owner, reservation_key=key, idempotency_key=key + ":refund")
            except KeyError:
                pass  # A crash before the reservation committed requires no refund.
        elif record.get("usage") == "message":
            state.entitlements.release_chat_message(owner, request_id=key)
        (path / "result.pptx").unlink(missing_ok=True)
        record["status"] = "failed"
    else:
        record.update(status="completed", progress=100)
    record["updated"] = time.time()
    deck_tasks.save(path, record)
    if record["status"] == "completed" and record.get("usage") == "message":
        try:
            state.entitlements.finish_chat_message(owner, request_id=task_usage_key(path))
        except Exception:
            logger.exception("deck_usage_finalize_failed id=%s", record["id"])
    for pattern in ("input.*", "attachment-*", "ai-*.json", "*.tmp", "*.working.pptx", "options.json"):
        for artifact in path.glob(pattern):
            artifact.unlink(missing_ok=True)


def schedule_deck_tasks(state):
    if not _scheduled.acquire(blocking=False):
        return

    def drain():
        try:
            root = state.settings.storage_dir / "_deck_tasks"
            if not root.is_dir():
                return
            with execution_lock(root / "worker.lock") as acquired:
                if not acquired:
                    return
                for path, record in deck_tasks.pending(root):
                    if record.get("retry_at", 0) > time.time():
                        continue
                    try:
                        run_task(state, path, record)
                    except Exception:
                        logger.exception("deck_task_recovery_failed id=%s", record["id"])
        finally:
            _scheduled.release()

    try:
        _worker.submit(drain)
    except BaseException:
        _scheduled.release()
        raise


@router.post("/{kind}/jobs/{task_id}", status_code=202)
def start_task(
    request: Request, kind: Tool, task_id: UUID,
    file: UploadFile | None = File(None), job_id: UUID | None = Form(None),
    instruction: str = Form("", max_length=2000), language: Language | None = Form(None),
    attachment: list[UploadFile] | None = File(None),
    audience: Literal["general", "technical", "executive", "classroom"] = Form("general"),
    count: int = Form(5, ge=3, le=8), focus: str = Form("", max_length=240),
    model: QAModel | None = Form(None),
    scope: Literal["all", "titles", "body"] = Form("all"),
    slides: str = Form("", max_length=120), font: str | None = Form(None),
    size: float | None = Form(None),
    alignment: Literal["left", "center", "right", "justify"] | None = Form(None),
    fix_mode: FixMode | None = Form(None),
    draft: str = Form("", max_length=36),
    generate_images: bool = Form(False),
    max_new_slides: int | None = Form(None, ge=1, le=249),
    exact_new_slides: int | None = Form(None, ge=1, le=40),
):
    identity = tool_identity(request, kind, mutate=True)
    owner = identity.owner_key
    path = deck_tasks.task_path(request.app.state.settings.storage_dir, owner, task_id)
    existing = deck_tasks.read(path)
    if existing:
        if existing["kind"] != kind:
            raise HTTPException(409, "This job identifier is already in use.")
        return public_task(existing)
    if (file is None) == (job_id is None) or (kind != "qa" and job_id is not None):
        raise HTTPException(422, "Choose one PowerPoint to continue.")
    if attachment and kind != "update":
        raise HTTPException(422, "Attachments are supported in Deck Update.")
    if fix_mode and kind != "fix":
        raise HTTPException(422, "This mode is only available in PPT Fixer.")
    if model and kind == "fix" and fix_mode != "improve":
        raise HTTPException(422, "Model selection in PPT Fixer is available for Improve slides.")
    if draft and (kind != "update" or not UPDATE_DRAFT.fullmatch(draft)):
        raise HTTPException(422, "Invalid PowerPoint update draft.")
    if (kind == "update" and model or kind == "qa" and model in PRO_MODELS) and request.app.state.settings.auth_enabled:
        if request.app.state.entitlements.account_snapshot(owner)["plan"] != "pro":
            raise HTTPException(402, "This feature requires an active Pro subscription.")
    instruction = instruction.strip()
    formatting = None
    selected_slides = []
    if kind == "fix" and fix_mode != "repair":
        selected_slides = requested_slides(slides)
        if font or size is not None or alignment:
            try:
                formatting = FormatEdit(scope=scope, slides=selected_slides, font=font, size=size, alignment=alignment)
            except ValidationError:
                raise HTTPException(422, "Choose a valid font, size, and alignment.") from None
        elif fix_mode != "improve" and (scope != "all" or selected_slides):
            raise HTTPException(422, "Choose a font, size, or alignment to apply to that selection.")
        if fix_mode != "improve" and not instruction and not formatting:
            raise HTTPException(422, "Choose a formatting change or enter an instruction.")
    if kind == "update" and not instruction:
        raise HTTPException(422, "Describe the update you want.")
    if (max_new_slides is not None or exact_new_slides is not None) and (kind != "update" or model is None):
        raise HTTPException(422, "A new-slide limit applies to AI Deck Update.")
    source_job = _owned_job(request, str(job_id)) if job_id is not None else None
    root = path.parent.parent
    now = time.time()
    record = {
        "id": str(task_id), "kind": kind, "status": "processing",
        "filename": Path(file.filename or "presentation.pptx").name if file else source_job.original_filename,
        "updated": now, "submitted": now, "resumable": True,
    }
    if kind == "qa":
        record["model"] = model or request.app.state.settings.openai_chat_model
    if kind == "update" and model:
        record["model"] = model
    if draft:
        record["draft"] = draft
    if fix_mode:
        record["mode"] = fix_mode
    if fix_mode == "improve":
        record["model"] = model or OpenAIModel.gpt_6_luna
    options = dict(
        owner=owner, context=None, instruction=instruction, language=language,
        formatting=formatting.model_dump(mode="json") if formatting else None,
        fix_mode=fix_mode, slides=selected_slides, input_name="input.pptx",
        audience=audience, count=count, focus=focus.strip(), generate_images=generate_images,
        max_new_slides=max_new_slides, exact_new_slides=exact_new_slides,
    )
    with deck_slot(request, staging=True):
        existing = deck_tasks.read(path)
        if existing:
            if existing["kind"] != kind:
                raise HTTPException(409, "This job identifier is already in use.")
            return public_task(existing)
        if len(deck_tasks.pending(root)) >= deck_tasks.QUEUE_LIMIT:
            raise HTTPException(429, "The deck queue is full. Try again after a job finishes.",
                                headers={"Retry-After": "5"})
        if job_id is not None:
            options["context"] = qa_context(request, job_id=job_id)
        stage_task(request, path, record, options, file, attachment)
    schedule_deck_tasks(request.app.state)
    return public_task(record)


def stage_task(request, path, record, options, file, attachment):
    if not deck_tasks.available(path):
        raise HTTPException(503, "Deck tools are temporarily at capacity. Try again later.")
    if path.exists():
        raise HTTPException(409, "This submission already exists. Check its status.")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    staging = Path(mkdtemp(prefix="staging-", dir=path.parent))
    kind, fix_mode, model = record["kind"], options["fix_mode"], record.get("model")
    check_credits = request.app.state.settings.auth_enabled
    owner = options["owner"]
    try:
        if file is not None:
            with uploaded_pptx(request, file, repair=fix_mode == "repair", update=kind == "update") as staged:
                if check_credits and fix_mode == "improve":
                    count = checked_slide_count(staged, options["slides"])
                    require_slide_balance(slide_credit_quote(request, owner, model, count))
                elif check_credits and kind == "update" and model:
                    count = checked_slide_count(staged, [])
                    planned_count = options["exact_new_slides"] or options["max_new_slides"] or 1
                    if count + planned_count > 250:
                        raise HTTPException(422, "Choose a smaller new-slide limit so the deck stays within 250 slides.")
                    require_slide_balance(slide_credit_quote(request, owner, model, planned_count))
                options["input_name"] = staged.name
                shutil.move(staged, staging / staged.name)
        names = []
        remaining = UPDATE_ATTACHMENT_BYTES
        if len(attachment or []) > 5:
            raise HTTPException(422, "Choose up to five reference files.")
        for index, reference in enumerate(attachment or []):
            if reference.size is not None and reference.size > remaining:
                raise HTTPException(413, "Reference files may total up to 50 MB.")
            target = staging / f"attachment-{index}"
            with target.open("wb") as output:
                while chunk := reference.file.read(min(1024 * 1024, remaining + 1)):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise HTTPException(413, "Reference files may total up to 50 MB.")
                    output.write(chunk)
            if not target.stat().st_size:
                raise HTTPException(422, "Reference files must not be empty.")
            names.append(Path(reference.filename or "").name)
        options["attachment_names"] = names
        deck_tasks.write_json(staging / "options.json", options)
        deck_tasks.save(staging, record)
        staging.rename(path)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def owned_task(request: Request, kind: Tool, task_id: UUID):
    owner = tool_identity(request, kind).owner_key
    path = deck_tasks.task_path(request.app.state.settings.storage_dir, owner, task_id)
    record = deck_tasks.read(path)
    if not record or record["kind"] != kind:
        raise HTTPException(404, "This job was not found or has expired.")
    return path, record


@router.get("/{kind}/jobs")
def recent_tasks(request: Request, kind: Tool, offset: int = Query(0, ge=0)):
    owner = tool_identity(request, kind).owner_key
    jobs, has_more = deck_tasks.recent_jobs(request.app.state.settings.storage_dir, owner, kind, offset=offset, limit=25)
    return JSONResponse({"jobs": jobs, "has_more": has_more}, headers={"Cache-Control": "private, no-store"})


@router.get("/{kind}/jobs/{task_id}")
def task_status(request: Request, kind: Tool, task_id: UUID):
    _, record = owned_task(request, kind, task_id)
    if record["status"] == "processing":
        schedule_deck_tasks(request.app.state)
    return JSONResponse(public_task(record),
                        headers={"Cache-Control": "private, no-store"})


@router.get("/{kind}/jobs/{task_id}/preview/{side}/{slide}")
def deck_preview(request: Request, kind: Literal["fix", "update"], task_id: UUID,
                 side: Literal["before", "after"], slide: int):
    path, record = owned_task(request, kind, task_id)
    image = path / f"preview-{side}-{slide}.png"
    if record["status"] != "completed" or not image.is_file():
        raise HTTPException(404, "This slide preview is unavailable.")
    return FileResponse(image, media_type="image/png", headers={"Cache-Control": "private, no-store"})


@router.get("/{kind}/jobs/{task_id}/download")
@router.head("/{kind}/jobs/{task_id}/download", include_in_schema=False)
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
    suffix = {"improve": "improved", "repair": "recovered", "inspection": "inspection"}.get(
        record.get("mode"), "formatted",
    ) if kind == "fix" else "updated"
    return FileResponse(output, media_type=PPTX_TYPE, filename=f"{filename}-{suffix}.pptx",
                        headers={"Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff"})
