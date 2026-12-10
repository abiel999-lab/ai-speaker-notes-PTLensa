"""Read operational metadata from the Notes deck-tool job store."""

import hashlib
import heapq
import json
import math
import re
import time
from collections import Counter
from pathlib import Path
from typing import Literal

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine

DeckTool = Literal["qa", "fix", "update"]
DeckJobStatus = Literal["processing", "completed", "failed", "inspection"]

# Match the job store's retention and interruption rules.
RETENTION_DAYS = {"qa": 30, "fix": 7, "update": 7}
STALE_SECONDS = 10 * 60
PROCESSING_TTL = 2 * 3600
RECENT_LIMIT = 100
MAX_RECORD_BYTES = 8 * 1024 * 1024
ACCOUNT_PATTERN = re.compile(r"[0-9a-f]{24}")
JOB_PATTERN = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
MODELS = ("gpt-6-luna", "gpt-6.1-terra", "gpt-6.2-sol", "gpt-5.6-luna", "GPT-6 Luna", "GPT-6.1 Terra", "GPT-6.2 Sol")
MODES = ("improve", "format", "repair", "inspection")
FAILURE_STAGES = ("setup", "read_slides", "prepare_questions", "repair", "edit_slides", "read_references", "render_preview")
FAILURE_CATEGORIES = ("HTTP_ERROR", "SLIDE_EDIT", "REFERENCE_READ", "AI_REQUEST", "INTERNAL_ERROR")
# Historical records only have a user-facing error. Match known messages exactly
# so diagnostic responses never echo provider errors, file paths, or slide content.
KNOWN_ERRORS = {
    "AI could not finish this request. Please try again.": "AI_REQUEST_FAILED",
    "Deck AI is temporarily unavailable.": "AI_UNAVAILABLE",
    "The deck needs selectable slide text or speaker notes.": "NO_SELECTABLE_TEXT",
    "The PowerPoint could not be opened. Save a new PPTX and try again.": "UNREADABLE_POWERPOINT",
    "This PowerPoint could not be recovered. Try a backup or a fresh export.": "RECOVERY_FAILED",
    "The uploaded file is not a valid PPTX package.": "INVALID_PPTX",
    "The PPTX archive is damaged and its readable parts do not form a presentation. Try an earlier version or export a fresh copy.": "ARCHIVE_UNRECOVERABLE",
    "The selected range extends past the last slide.": "SLIDE_RANGE_INVALID",
    "No safe changes were found. Try a more specific instruction or another slide range.": "NO_SAFE_CHANGES",
    "No matching edits were found. Try describing the text or slide more specifically.": "NO_MATCHING_EDITS",
    "No new slides were planned. Describe the slides you want to add.": "NO_NEW_SLIDES",
    "The deck took too long to improve. Select a smaller slide range and try again.": "EDIT_TIMEOUT",
    "This job could not finish. Try submitting it again.": "INTERNAL_ERROR",
    "PDF_PASSWORD_REQUIRED": "PDF_PASSWORD_REQUIRED",
    "INVALID_PDF": "INVALID_PDF",
    "INVALID_DOCX": "INVALID_DOCX",
    "DOCUMENT_HAS_NO_SELECTABLE_TEXT": "REFERENCE_NO_SELECTABLE_TEXT",
    "DOCUMENT_SIZE_LIMIT": "REFERENCE_SIZE_LIMIT",
}


def _failure_log(record: dict, interrupted: bool) -> dict:
    if interrupted:
        return {"code": "JOB_INTERRUPTED", "stage": None, "http_status": None}
    error = record.get("error")
    failure = record.get("failure")
    failure = failure if isinstance(failure, dict) else {}
    category, stage, status = failure.get("category"), failure.get("stage"), failure.get("http_status")
    code = KNOWN_ERRORS.get(error) if isinstance(error, str) else None
    return {
        "code": code or (category if category in FAILURE_CATEGORIES else "JOB_FAILED"),
        "stage": stage if stage in FAILURE_STAGES else None,
        "http_status": status if type(status) is int and 400 <= status <= 599 else None,
    }


def resolve_deck_accounts(engine: Engine, accounts: set[str]) -> dict[str, str]:
    """Resolve retained job owners against the application's account directory."""
    if not accounts:
        return {}
    if engine.dialect.name == "postgresql":
        query = text(
            "SELECT LEFT(ENCODE(SHA256(CONVERT_TO(subject, 'UTF8')), 'hex'), 24) AS account, "
            "display_name, username FROM users "
            "WHERE LEFT(ENCODE(SHA256(CONVERT_TO(subject, 'UTF8')), 'hex'), 24) IN :accounts"
        ).bindparams(bindparam("accounts", expanding=True))
        with engine.connect() as conn:
            return {
                row.account: row.display_name or row.username
                for row in conn.execute(query, {"accounts": sorted(accounts)})
            }
    result = {}
    with engine.connect() as conn:
        for row in conn.execution_options(yield_per=250).execute(text("SELECT subject, display_name, username FROM users")):
            account = hashlib.sha256(row.subject.encode()).hexdigest()[:24]
            if account in accounts:
                result[account] = row.display_name or row.username
    return result


def _job_metadata(task: Path, kind: DeckTool, now: float) -> dict | None:
    state = task / "state.json"
    if state.is_symlink():
        return None
    try:
        with state.open("rb") as handle:
            data = handle.read(MAX_RECORD_BYTES + 1)
        if len(data) > MAX_RECORD_BYTES:
            return None
        record = json.loads(data)
    except (FileNotFoundError, UnicodeError, ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or record.get("kind") != kind or record.get("id") != task.name:
        return None
    status, updated = record.get("status"), record.get("updated")
    if status not in ("processing", "completed", "failed") or type(updated) not in (int, float):
        return None
    if not 0 < updated <= now + 60 or not math.isfinite(updated):
        return None
    age = now - updated
    ttl = PROCESSING_TTL if status == "processing" else RETENTION_DAYS[kind] * 86400
    if age >= ttl:
        return None

    mode = record.get("mode")
    interrupted = status == "processing" and age >= STALE_SECONDS
    if interrupted:
        status = "failed"
    elif kind == "fix" and status == "completed" and mode == "inspection":
        status = "inspection"
    model, progress, filename = record.get("model"), record.get("progress"), record.get("filename")
    return {
        "id": task.name,
        "filename": filename.replace("\\", "/").rsplit("/", 1)[-1][:250] if isinstance(filename, str) else None,
        "status": status,
        "updated": updated,
        "mode": mode if kind == "fix" and mode in MODES else None,
        "model": model if model in MODELS else None,
        "progress": progress if status == "processing" and type(progress) is int and 0 <= progress <= 100 else None,
        "interrupted": interrupted,
        "failure": _failure_log(record, interrupted) if status == "failed" else None,
    }


def read_deck_tool_activity(root: Path, kind: DeckTool, status: DeckJobStatus | None) -> dict:
    now = time.time()
    counts: Counter = Counter()
    accounts = 0
    recent = []
    for account in root.iterdir():
        if not ACCOUNT_PATTERN.fullmatch(account.name) or account.is_symlink() or not account.is_dir():
            continue
        has_jobs = False
        try:
            for task in account.iterdir():
                if not JOB_PATTERN.fullmatch(task.name) or task.is_symlink() or not task.is_dir():
                    continue
                item = _job_metadata(task, kind, now)
                if item is None:
                    continue
                has_jobs = True
                counts[item["status"]] += 1
                if status is None or status == item["status"]:
                    item["account_ref"] = account.name
                    entry = (item["updated"], item["id"], account.name, item)
                    if len(recent) < RECENT_LIMIT:
                        heapq.heappush(recent, entry)
                    else:
                        heapq.heappushpop(recent, entry)
        except FileNotFoundError:
            # A concurrent job cleanup can remove directories during the scan.
            pass
        accounts += has_jobs
    return {
        "retention_days": RETENTION_DAYS[kind],
        "counts": {key: counts[key] for key in ("processing", "completed", "failed", "inspection")},
        "total": counts.total(),
        "accounts": accounts,
        "jobs": [entry[3] for entry in sorted(recent, reverse=True)],
    }
