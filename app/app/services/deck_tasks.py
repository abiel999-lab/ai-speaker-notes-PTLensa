"""Disk-backed browser-resumable results for the deck tools."""
from __future__ import annotations

import hashlib
import json
import shutil
import time
from pathlib import Path

TTL = 2 * 3600
QA_TTL = 30 * 86400
FIX_TTL = 7 * 86400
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
    if record.get("status") == "processing":
        return TTL
    return {"qa": QA_TTL, "fix": FIX_TTL}.get(record.get("kind"), TTL)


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


def recent_jobs(storage: Path, owner: str, kind: str, *, offset: int, limit: int) -> tuple[list[dict], bool]:
    directory = _owner_tasks(storage, owner)
    records = []
    for state in directory.glob("*/state.json"):
        record = read(state.parent)
        if record and record.get("kind") == kind:
            records.append({key: record[key] for key in (
                "id", "filename", "status", "updated", "model", "mode", "artifacts_expired",
            ) if key in record})
    records.sort(key=lambda item: (item["updated"], item["id"]), reverse=True)
    return records[offset : offset + limit], len(records) > offset + limit


def available(path: Path) -> bool:
    root = path.parent.parent
    total = 0
    finished_fixes = []
    now = time.time()
    for task in root.glob("*/*"):
        if not task.is_dir():
            continue
        try:
            record = _read_record(task)
            if now - task.stat().st_mtime >= TTL:
                if not record or now - record["updated"] >= _ttl(record):
                    shutil.rmtree(task, ignore_errors=True)
                    continue
            size = sum(file.stat().st_size for file in task.iterdir())
            total += size
            if (record and record.get("kind") == "fix" and record.get("status") == "completed"
                    and not record.get("artifacts_expired")):
                finished_fixes.append((record["updated"], task))
        except FileNotFoundError:
            continue
    budget = DISK_LIMIT - 165 * 1024 * 1024
    # Keep history metadata while releasing old binary artifacts under disk pressure.
    for _, task in sorted(finished_fixes):
        if total <= budget:
            break
        for artifact in (*task.glob("preview-*.png"), task / "result.pptx"):
            try:
                size = artifact.stat().st_size
                artifact.unlink()
                total -= size
            except FileNotFoundError:
                continue
        record = _read_record(task)
        if record and not record.get("artifacts_expired"):
            save(task, {**record, "artifacts_expired": True, "preview": []})
    return total <= budget
