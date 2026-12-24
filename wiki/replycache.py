"""Model replies saved on disk, so an identical request is not run twice.

The key is a hash of the whole request (model, messages, format, options) and the model's digest, so a
changed article, prompt, setting or re-pulled model is a new request. Off unless `use()` was called:
only wiki/query.py turns it on. A cache problem never stops an answer; the model is asked instead.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import time
from pathlib import Path

from wiki import backend

KEEP_ALIVE = "30m"   # how long Ollama keeps the model loaded after a request (its default is 5m)
MAX_AGE_DAYS = 30

_path: Path | None = None
_digest = ""
hits = 0


def _model_digest(url: str, model: str) -> str:
    return backend.model_digest(url, model)


@contextlib.contextmanager
def _db():
    db = sqlite3.connect(_path, timeout=10)
    try:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS replies (key TEXT PRIMARY KEY, reply TEXT, at REAL)")
            yield db
    finally:
        db.close()


def use(path: Path | None, url: str = "", model: str = "") -> None:
    """Cache replies in `path`; None turns the cache off. Also off when the model's digest is unknown."""
    global _path, _digest, hits
    hits, _path = 0, None
    _digest = _model_digest(url, model) if path else ""
    if not _digest:
        return
    _path = path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _db() as db:
            db.execute("DELETE FROM replies WHERE at < ?", (time.time() - MAX_AGE_DAYS * 86400,))
    except (OSError, sqlite3.Error):
        _path = None


class _Saved:
    """Stands in for a successful `requests` response."""
    status_code = 200

    def __init__(self, data: dict):
        self._data = data

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self._data


def _usable(body: dict, data: dict) -> bool:
    """Only a complete reply is saved, so a cut-off or broken one is asked for again."""
    try:
        content = data["message"]["content"]
        if data.get("done_reason") == "length" or not content.strip():
            return False
        return "format" not in body or isinstance(json.loads(content), dict)
    except (KeyError, TypeError, AttributeError, ValueError):
        return False


def post(url: str, body: dict, timeout: int):
    """`requests.post` to Ollama's chat API, answered from the cache when this request was seen before."""
    global hits
    sent = {**body, "keep_alive": KEEP_ALIVE}
    if _path is None:
        return backend.post(url, sent, timeout)
    key = hashlib.sha256(json.dumps([_digest, body], sort_keys=True).encode()).hexdigest()
    try:
        with _db() as db:
            row = db.execute("SELECT reply FROM replies WHERE key=?", (key,)).fetchone()
        if row:
            hits += 1
            return _Saved(json.loads(row[0]))
    except (sqlite3.Error, ValueError):
        pass
    res = backend.post(url, sent, timeout)
    if res.status_code == 200:
        data = res.json()
        if _usable(body, data):
            try:
                with _db() as db:
                    db.execute("INSERT OR REPLACE INTO replies VALUES (?,?,?)",
                               (key, json.dumps(data), time.time()))
            except sqlite3.Error:
                pass
    return res


def stream(url: str, body: dict, timeout: int):
    """The reply's text as it arrives (strings). A request seen before is answered from the cache in one piece;
    a new one is saved when it ends complete, under the same key `post` uses, so either call can reuse it."""
    global hits
    sent = {**body, "keep_alive": KEEP_ALIVE}
    key = None
    if _path is not None:
        key = hashlib.sha256(json.dumps([_digest, body], sort_keys=True).encode()).hexdigest()
        try:
            with _db() as db:
                row = db.execute("SELECT reply FROM replies WHERE key=?", (key,)).fetchone()
            if row:
                hits += 1
                yield json.loads(row[0])["message"]["content"]
                return
        except (sqlite3.Error, ValueError, KeyError, TypeError):
            pass
    text, reason = [], "stop"
    for part in backend.stream(url, sent, timeout):
        if isinstance(part, dict):
            reason = part.get("done_reason", reason)
        else:
            text.append(part)
            yield part
    data = {"message": {"role": "assistant", "content": "".join(text)}, "done_reason": reason}
    if key and _usable(body, data):
        try:
            with _db() as db:
                db.execute("INSERT OR REPLACE INTO replies VALUES (?,?,?)", (key, json.dumps(data), time.time()))
        except sqlite3.Error:
            pass
