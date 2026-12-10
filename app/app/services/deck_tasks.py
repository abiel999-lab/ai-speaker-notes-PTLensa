"""Disk-backed browser-resumable results for the deck tools."""
from __future__ import annotations

import hashlib
import json
import shutil
import time
from pathlib import Path
from uuid import uuid4

from app.services.deck_ai import generate_json

TTL = 2 * 3600
QA_TTL = 30 * 86400
FIX_TTL = 7 * 86400
STALE_SECONDS = 10 * 60
DISK_LIMIT = 384 * 1024 * 1024
QUEUE_LIMIT = 4
MAX_ATTEMPTS = 3


def _owner_tasks(storage: Path, owner: str) -> Path:
    account = hashlib.sha256(owner.encode()).hexdigest()[:24]
    return storage / "_deck_tasks" / account


def task_path(storage: Path, owner: str, job_id) -> Path:
    return _owner_tasks(storage, owner) / str(job_id)


def save(path: Path, record: dict) -> None:
    write_json(path / "state.json", record)


def write_json(destination: Path, payload: dict) -> None:
    temporary = destination.with_suffix(f".{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        for attempt in range(4):
            try:
                temporary.replace(destination)
                return
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(.01)
    finally:
        temporary.unlink(missing_ok=True)


def pending(root: Path) -> list[tuple[Path, dict]]:
    jobs = []
    for state in root.glob("*/*/state.json"):
        record = _read_record(state.parent)
        if (record and state.parent.name == record.get("id")
                and record.get("resumable") and record.get("status") == "processing"):
            jobs.append((state.parent, record))
    return sorted(jobs, key=lambda job: (job[1]["submitted"], job[1]["id"]))


def checkpointed_generation(path: Path):
    def complete(client, *, schema, **kwargs):
        request = json.dumps({**kwargs, "schema": schema.model_json_schema()}, sort_keys=True)
        checkpoint = path / f"ai-{hashlib.sha256(request.encode()).hexdigest()}.json"
        try:
            return schema.model_validate_json(checkpoint.read_bytes())
        except (FileNotFoundError, ValueError):
            result = generate_json(client, schema=schema, **kwargs)
            write_json(checkpoint, result.model_dump(mode="json"))
            return result

    return complete


def _read_record(path: Path) -> dict | None:
    for attempt in range(4):
        try:
            return json.loads((path / "state.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return None
        except PermissionError:
            if attempt == 3:
                return None
            time.sleep(.01)


def _ttl(record: dict) -> int:
    if record.get("status") == "processing":
        return TTL
    return {"qa": QA_TTL, "fix": FIX_TTL, "update": FIX_TTL}.get(record.get("kind"), TTL)


def read(path: Path) -> dict | None:
    record = _read_record(path)
    if not record:
        return None
    age = time.time() - record["updated"]
    if record.get("resumable") and record["status"] == "processing":
        return record
    if (record["status"] == "processing" and age >= STALE_SECONDS
            and record.get("kind") in {"fix", "update"} and record.get("output_validated")
            and (path / "result.pptx").is_file()):
        record = {**record, "status": "completed", "progress": 100,
                  "message": "PowerPoint recovered. Preview may be unavailable."}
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
                "id", "filename", "status", "updated", "model", "mode", "artifacts_expired", "draft",
            ) if key in record})
    records.sort(key=lambda item: (item["updated"], item["id"]), reverse=True)
    return records[offset : offset + limit], len(records) > offset + limit


def available(path: Path) -> bool:
    root = path.parent.parent
    total = 0
    finished_decks = []
    now = time.time()
    for task in root.glob("*/*"):
        if not task.is_dir():
            continue
        try:
            record = _read_record(task)
            if now - task.stat().st_mtime >= TTL:
                if not record or task.name != record.get("id") or (
                    not (record.get("resumable") and record["status"] == "processing")
                    and now - record["updated"] >= _ttl(record)
                ):
                    shutil.rmtree(task, ignore_errors=True)
                    continue
            size = sum(file.stat().st_size for file in task.iterdir())
            total += size
            if (record and record.get("kind") in {"fix", "update"} and record.get("status") == "completed"
                    and not record.get("artifacts_expired")):
                finished_decks.append((record["updated"], task))
        except FileNotFoundError:
            continue
    budget = DISK_LIMIT - 181 * 1024 * 1024
    # Keep history metadata while releasing old binary artifacts under disk pressure.
    for _, task in sorted(finished_decks):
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
