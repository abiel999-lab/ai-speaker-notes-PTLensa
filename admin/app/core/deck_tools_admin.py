"""Read operational metadata from the Notes deck-tool job store."""

import heapq
import json
import math
import re
import time
from collections import Counter
from pathlib import Path
from typing import Literal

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
MODELS = ("gpt-6-luna", "gpt-6.1-terra", "GPT-6 Luna", "GPT-6.1 Terra")
MODES = ("improve", "format", "repair", "inspection")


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
    model, progress = record.get("model"), record.get("progress")
    return {
        "id": task.name,
        "status": status,
        "updated": updated,
        "mode": mode if kind == "fix" and mode in MODES else None,
        "model": model if model in MODELS else None,
        "progress": progress if status == "processing" and type(progress) is int and 0 <= progress <= 100 else None,
        "interrupted": interrupted,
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
