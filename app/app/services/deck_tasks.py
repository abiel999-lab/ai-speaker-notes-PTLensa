"""Disk-backed browser-resumable results for the deck tools."""
from __future__ import annotations

import hashlib
import json
import shutil
import time
from pathlib import Path

TTL = 2 * 3600
STALE_SECONDS = 10 * 60
DISK_LIMIT = 256 * 1024 * 1024


def task_path(storage: Path, owner: str, job_id) -> Path:
    account = hashlib.sha256(owner.encode()).hexdigest()[:24]
    return storage / "_deck_tasks" / account / str(job_id)


def save(path: Path, record: dict) -> None:
    temporary = path / "state.tmp"
    temporary.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path / "state.json")


def read(path: Path) -> dict | None:
    try:
        record = json.loads((path / "state.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    age = time.time() - record["updated"]
    if age >= TTL:
        return None
    if record["status"] == "processing" and age >= STALE_SECONDS:
        return {**record, "status": "failed", "error": "The server interrupted this job. Submit a new job to try again."}
    return record


def available(path: Path) -> bool:
    root = path.parent.parent
    total = 0
    now = time.time()
    for task in root.glob("*/*"):
        if not task.is_dir():
            continue
        try:
            if now - task.stat().st_mtime >= TTL:
                shutil.rmtree(task, ignore_errors=True)
                continue
            for file in task.iterdir():
                total += file.stat().st_size
        except FileNotFoundError:
            continue
    # Leave enough room for one maximal input, attachment and output.
    return total <= DISK_LIMIT - 80 * 1024 * 1024
