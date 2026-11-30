"""Short-lived handoffs and server-side revocation for NotePreso sessions."""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class SuiteState:
    def __init__(self, storage: Path):
        directory = storage / "_suite_auth"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / "auth.sqlite"
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS entries (key TEXT PRIMARY KEY, value TEXT NOT NULL, expires REAL NOT NULL)")
        self.path.chmod(0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=4)
        try:
            with db:
                yield db
        finally:
            db.close()

    def put(self, namespace: str, key: str, value, ttl: int) -> None:
        with self.connect() as db:
            now = time.time()
            db.execute("DELETE FROM entries WHERE expires<=?", (now,))
            db.execute("INSERT OR REPLACE INTO entries VALUES (?,?,?)",
                       (namespace + ":" + digest(key), json.dumps(value), now + ttl))

    def issue(self, namespace: str, value, ttl: int) -> str:
        code = secrets.token_urlsafe(32)
        self.put(namespace, code, value, ttl)
        return code

    def read(self, namespace: str, key: str):
        with self.connect() as db:
            row = db.execute("SELECT value FROM entries WHERE key=? AND expires>?",
                             (namespace + ":" + digest(key), time.time())).fetchone()
        return json.loads(row[0]) if row else None

    def consume(self, namespace: str, key: str):
        with self.connect() as db:
            row = db.execute("DELETE FROM entries WHERE key=? AND expires>? RETURNING value",
                             (namespace + ":" + digest(key), time.time())).fetchone()
        return json.loads(row[0]) if row else None

    def revoke(self, owner: str, ttl: int) -> None:
        self.put("revoked", owner, time.time(), ttl)

    def is_revoked(self, owner: str, issued_at: float) -> bool:
        cutoff = self.read("revoked", owner)
        return cutoff is not None and issued_at <= cutoff
