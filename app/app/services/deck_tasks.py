"""Disk-backed browser-resumable results for the deck tools."""
from __future__ import annotations

import hashlib
import json
import shutil
import time
from pathlib import Path

TTL = 2 * 3600
QA_TTL = 30 * 86400
STALE_SECONDS = 10 * 60
DISK_LIMIT = 256 * 1024 * 1024


def _owner_tasks(storage: Path, owner: str) -> Path:
    account = hashlib.sha256(owner.encode()).hexdigest()[:24]
    return storage / "_deck_tasks" / account


def task_path(storage: Path, owner: str, job_id) -> Path:
    return _owner_tasks(storage, owner) / str(job_id)


def save(path: Path, record: dict) -> None:
    temporary = path / "state.tmp"
    temporary.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path / "state.json")


def _read_record(path: Path) -> dict | None:
    try:
        return json.loads((path / "state.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def _ttl(record: dict) -> int:
    return QA_TTL if record.get("kind") == "qa" and record.get("status") != "processing" else TTL


def read(path: Path) -> dict | None:
    record = _read_record(path)
    if not record:
        return None
    age = time.time() - record["updated"]
    if age >= _ttl(record):
        return None
    if record["status"] == "processing" and age >= STALE_SECONDS:
        return {**record, "status": "failed", "error": "The server interrupted this job. Submit a new job to try again."}
    return record


def recent_qa(storage: Path, owner: str, *, offset: int, limit: int) -> tuple[list[dict], bool]:
    directory = _owner_tasks(storage, owner)
    records = []
    for state in directory.glob("*/state.json"):
        record = read(state.parent)
        if record and record.get("kind") == "qa":
            records.append({key: record[key] for key in ("id", "filename", "status", "updated", "model") if key in record})
    records.sort(key=lambda item: (item["updated"], item["id"]), reverse=True)
    return records[offset : offset + limit], len(records) > offset + limit


def available(path: Path) -> bool:
    root = path.parent.parent
    total = 0
    now = time.time()
    for task in root.glob("*/*"):
        if not task.is_dir():
            continue
        try:
            if now - task.stat().st_mtime >= TTL:
                record = _read_record(task)
                if not record or now - record["updated"] >= _ttl(record):
                    shutil.rmtree(task, ignore_errors=True)
                    continue
            for file in task.iterdir():
                total += file.stat().st_size
        except FileNotFoundError:
            continue
    # Leave enough room for one maximal input, attachment and output.
    return total <= DISK_LIMIT - 80 * 1024 * 1024
