from __future__ import annotations

import logging
from contextlib import contextmanager
from json import dumps
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
from uuid import UUID, uuid4

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response, StreamingResponse

from app.api.routes import _owned_job, _reject_cross_site_browser_request, _require_api_access
from app.core.entitlements import PlanLimitError
from app.core.security import UploadValidationError, validate_pptx_package
from app.domain.models import Language, PresentationDeck
from app.services.chat import JobChatService
from app.services.deck_ai import DeckAIError
from app.services.deck_update import update_deck
from app.services.document_extract import DocumentError, MAX_BYTES
from app.services.ppt_editor import PPTX_TYPE, EditError, EditedDeck
from app.services.ppt_fixer import fix_deck
from app.services.qa_prep import Questions, prepare_questions, slide_context
from app.services.update_attachment import attachment_text

router = APIRouter(prefix="/api/v1/deck-tools", tags=["deck tools"])
logger = logging.getLogger(__name__)
PRESENTATION_ORIGIN = "https://presentation.notepreso.com"
PRESENTATION_EDITOR_PATH = "/deck-update/workspace"
PRESENTATION_UPDATE_PATH = "/api/v1/deck-tools/update"


async def presentation_deck_cors(request: Request, call_next):
    """Expose exactly the inline update form and API to the Presentation workspace."""
    if request.url.path not in {PRESENTATION_EDITOR_PATH, PRESENTATION_UPDATE_PATH}:
        return await call_next(request)

    trusted = request.headers.get("origin") == PRESENTATION_ORIGIN
    if trusted and request.method == "OPTIONS":
        response = Response(status_code=204)
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Requested-With, X-CSRF-Token"
        response.headers["Access-Control-Max-Age"] = "600"
    else:
        response = await call_next(request)
    response.headers.add_vary_header("Origin")
    if trusted:
        response.headers["Access-Control-Allow-Origin"] = PRESENTATION_ORIGIN
        response.headers["Access-Control-Allow-Credentials"] = "true"
    return response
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


def access(request: Request, *, presentation_update: bool = False):
    if not (presentation_update and request.headers.get("origin") == PRESENTATION_ORIGIN):
        _reject_cross_site_browser_request(request)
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


@router.post("/qa", response_model=Questions)
def qa(
    request: Request,
    file: UploadFile | None = File(None),
    job_id: UUID | None = Form(None),
    language: Language | None = Form(None),
):
    owner, client, model = access(request)
    if (file is None) == (job_id is None):
        raise HTTPException(422, "Select one PowerPoint to prepare questions.")
    with deck_slot():
        if job_id is not None:
            job = _owned_job(request, str(job_id))
            path = Path(job.input_path)
            if not path.is_file():
                raise HTTPException(404, "This PowerPoint has expired. Upload the original to continue.")
            metadata = path.parent / "presentation.json"
            try:
                deck = PresentationDeck.model_validate_json(metadata.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                deck, notes = parse_deck(request, path)
            else:
                notes = {}
            notes.update(JobChatService._checkpoint_notes(path.parent))
            context = slide_context(deck, notes)
        else:
            with uploaded_pptx(request, file) as path:
                deck, notes = parse_deck(request, path)
                context = slide_context(deck, notes)
        if not context:
            raise HTTPException(422, "The deck needs selectable slide text or speaker notes.")
        with ai_usage(request, owner):
            return prepare_questions(client, model, context, language)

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
    owner, client, model = access(request)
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
    owner, client, model = access(request, presentation_update=True)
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
