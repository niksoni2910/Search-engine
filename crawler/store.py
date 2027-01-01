"""SQLite store: handled links, per-query look-back times, and links still waiting for a result."""
from __future__ import annotations

import dataclasses
import datetime as dt
import difflib
import hashlib
import json
import re
import sqlite3
import threading
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Query parameters that only track clicks and never change the page.
_TRACKING = re.compile(r"^(utm_.*|fbclid|gclid|ref|ref_src|cmpid|mc_cid|mc_eid|ocid|from|src)$", re.I)


def clean_url(url: str) -> str:
    p = urlsplit(url.strip())
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not _TRACKING.match(k)]
    path = p.path.rstrip("/") or "/"
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), path, urlencode(query), ""))


def url_hash(url: str) -> str:
    return hashlib.sha256(clean_url(url).encode("utf-8")).hexdigest()


def norm_title(title: str) -> str:
    return re.sub(r"[^\w]+", " ", (title or "").lower(), flags=re.UNICODE).strip()


def titles_similar(nt_a: str, nt_b: str, threshold: float) -> bool:
    """True when two normalized titles meet the similarity threshold."""
    if not nt_a or not nt_b:
        return False
    la, lb = len(nt_a), len(nt_b)
    if 2 * min(la, lb) < threshold * (la + lb):
        return False
    return difflib.SequenceMatcher(None, nt_a, nt_b).ratio() >= threshold


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # Search workers write links while the run is still going, so the
        # next run can finish what a stopped one had found.
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self._lock = threading.RLock()
        self._pending_cursor: dict[str, int] = {}
        self._pending_feed_cache: dict[str, tuple] = {}
        self._pending_searched: list[str] = []
        self._recent_titles_cache: dict[int, list[tuple[str, str]]] = {}
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS links (
                url_hash   TEXT PRIMARY KEY,
                url        TEXT,
                title      TEXT,
                norm_title TEXT,
                status     TEXT,      -- saved / filtered / old / duplicate / blocked / failed
                reason     TEXT,
                attempts   INTEGER DEFAULT 0,
                saved_path TEXT,
                first_seen TEXT,
                updated    TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_links_first_seen ON links(first_seen);
            CREATE TABLE IF NOT EXISTS tier_state (
                tier     TEXT PRIMARY KEY,
                last_run TEXT,
                cursor   INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS term_state (
                query         TEXT PRIMARY KEY,   -- search text + edition
                last_searched TEXT
            );
            CREATE TABLE IF NOT EXISTS queue (     -- links found but not fetched yet
                url_hash TEXT PRIMARY KEY,
                data     TEXT,
                added    TEXT,
                tries    INTEGER DEFAULT 0      -- times a later run started on it again
            );
            CREATE TABLE IF NOT EXISTS feed_cache (
                url      TEXT PRIMARY KEY,
                etag     TEXT,
                modified TEXT
            );
            """
        )
        # Older databases: add the columns that track article versions.
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(links)")}
        for name, kind in (("last_checked", "TEXT"), ("version", "INTEGER DEFAULT 1")):
            if name not in cols:
                self.db.execute(f"ALTER TABLE links ADD COLUMN {name} {kind}")
        if "tries" not in {r[1] for r in self.db.execute("PRAGMA table_info(queue)")}:
            self.db.execute("ALTER TABLE queue ADD COLUMN tries INTEGER DEFAULT 0")
        self.db.commit()

    # ---------------- links ----------------
    def is_done(self, url: str, max_attempts: int) -> bool:
        """True if this link was already handled (or failed too often)."""
        row = self.db.execute(
            "SELECT status, attempts FROM links WHERE url_hash=?", (url_hash(url),)
        ).fetchone()
        if not row:
            return False
        status, attempts = row
        return status != "failed" or attempts >= max_attempts

    def outcome(self, url: str) -> tuple[str, str]:
        """(status, reason) recorded for a link, or two empty strings."""
        return self.db.execute("SELECT status, reason FROM links WHERE url_hash=?", (url_hash(url),)).fetchone() or ("", "")

    def done_hashes(self, max_attempts: int) -> set[str]:
        """url_hash of every link is_done() would answer True for, for threads that only need to look."""
        rows = self.db.execute("SELECT url_hash FROM links WHERE status != 'failed' OR attempts >= ?", (max_attempts,))
        return {r[0] for r in rows}

    def record(self, url: str, status: str, title: str = "", reason: str = "", saved_path: str = "") -> None:
        h, ts = url_hash(url), now_iso()
        cleaned, nt = clean_url(url), norm_title(title)
        row = self.db.execute("SELECT attempts FROM links WHERE url_hash=?", (h,)).fetchone()
        attempts = (row[0] if row else 0) + (1 if status == "failed" else 0)
        with self._lock:
            self.db.execute(
                """INSERT INTO links(url_hash,url,title,norm_title,status,reason,attempts,saved_path,first_seen,updated)
                   VALUES(?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(url_hash) DO UPDATE SET
                     title=COALESCE(NULLIF(excluded.title,''),links.title),
                     norm_title=COALESCE(NULLIF(excluded.norm_title,''),links.norm_title),
                     status=excluded.status, reason=excluded.reason, attempts=excluded.attempts,
                     saved_path=excluded.saved_path, updated=excluded.updated""",
                (h, cleaned, title, nt, status, reason, attempts, saved_path, ts, ts),
            )
            self.db.execute("DELETE FROM queue WHERE url_hash=?", (h,))
            self.db.commit()
        if status == "saved" and nt:
            for cached in self._recent_titles_cache.values():
                cached.append((cleaned, nt))

    def recheck_due(self, url: str, hours: float, days: float) -> dict | None:
        """A saved article that is worth downloading again: first seen less than
        `days` ago and not looked at for `hours`."""
        row = self.db.execute(
            "SELECT status, saved_path, COALESCE(version, 1), first_seen, COALESCE(last_checked, updated) "
            "FROM links WHERE url_hash=?", (url_hash(url),)).fetchone()
        if not row or row[0] != "saved" or not row[1]:
            return None
        now = dt.datetime.now(dt.timezone.utc)
        if now - dt.datetime.fromisoformat(row[3]) > dt.timedelta(days=days):
            return None
        if now - dt.datetime.fromisoformat(row[4]) < dt.timedelta(hours=hours):
            return None
        return {"saved_path": row[1], "version": row[2]}

    def mark_checked(self, saved_path: str) -> None:
        self.db.execute("UPDATE links SET last_checked=? WHERE saved_path=?", (now_iso(), saved_path))
        self.db.commit()

    def new_version(self, old_path: str, new_path: str, version: int) -> None:
        """Point the article's records at its newest file. The older file stays on disk."""
        self.db.execute(
            "UPDATE links SET saved_path=?, version=?, status='saved', last_checked=?, updated=? WHERE saved_path=?",
            (new_path, version, now_iso(), now_iso(), old_path))
        self.db.commit()

    def similar_title(self, title: str, threshold: float, window_days: int) -> str | None:
        """Return the URL of an already-saved story whose title is very similar, if any."""
        nt = norm_title(title)
        if len(nt) < 20:
            return None
        rows = self._recent_titles_cache.get(window_days)
        if rows is None:
            since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=window_days)).isoformat()
            rows = self.db.execute(
                "SELECT url, norm_title FROM links WHERE status = 'saved' AND first_seen >= ?",
                (since,),
            ).fetchall()
            self._recent_titles_cache[window_days] = list(rows)
        for url, other in rows:
            if titles_similar(nt, other, threshold):
                return url
        return None

    # ---------------- tiers ----------------
    def tier_due(self, tier: str, every_hours: float) -> bool:
        row = self.db.execute("SELECT last_run FROM tier_state WHERE tier=?", (tier,)).fetchone()
        if not row or not row[0]:
            return True
        last = dt.datetime.fromisoformat(row[0])
        # 5-minute grace so a scheduled job that starts a bit early still counts
        return dt.datetime.now(dt.timezone.utc) - last >= dt.timedelta(hours=every_hours) - dt.timedelta(minutes=5)

    def next_terms(self, tier: str, terms: list[str], n: int) -> list[str]:
        """Rotate through a tier's terms: return the next n, wrapping around."""
        if not terms:
            return []
        row = self.db.execute("SELECT cursor FROM tier_state WHERE tier=?", (tier,)).fetchone()
        cursor = (row[0] if row else 0) % len(terms)
        n = min(n, len(terms))
        picked = [terms[(cursor + i) % len(terms)] for i in range(n)]
        self._pending_cursor[tier] = (cursor + n) % len(terms)
        return picked

    def mark_tier_run(self, tier: str) -> None:
        row = self.db.execute("SELECT cursor FROM tier_state WHERE tier=?", (tier,)).fetchone()
        cursor = self._pending_cursor.get(tier, row[0] if row else 0)
        self.db.execute(
            """INSERT INTO tier_state(tier,last_run,cursor) VALUES(?,?,?)
               ON CONFLICT(tier) DO UPDATE SET last_run=excluded.last_run, cursor=excluded.cursor""",
            (tier, now_iso(), cursor),
        )
        self.db.commit()

    # ---------------- look-back windows ----------------
    def last_searched(self, key: str) -> dt.datetime | None:
        row = self.db.execute("SELECT last_searched FROM term_state WHERE query=?", (key,)).fetchone()
        return dt.datetime.fromisoformat(row[0]) if row and row[0] else None

    def searched(self, key: str) -> None:
        """Remember a search; saved at the end of the run (commit_searched)."""
        with self._lock:
            self._pending_searched.append(key)

    def note_search(self, key: str) -> None:
        """Remember one finished search immediately, so a stopped run keeps it."""
        with self._lock:
            self._pending_searched.append(key)
            self._flush_searched(dt.datetime.now(dt.timezone.utc))

    def run_started(self, when: dt.datetime) -> dt.datetime | None:
        """Mark a run as under way. If earlier runs never finished, returns when the first of them started."""
        cut_short = self.last_searched("_open")
        with self._lock:
            self.db.execute("INSERT OR IGNORE INTO term_state VALUES ('_open', ?)", (when.isoformat(timespec="seconds"),))
            self.db.commit()
        return cut_short

    def run_finished(self) -> None:
        with self._lock:
            self.db.execute("DELETE FROM term_state WHERE query = '_open'")
            self.db.commit()

    def commit_searched(self, when: dt.datetime) -> None:
        with self._lock:
            self._flush_searched(when)

    def _flush_searched(self, when: dt.datetime) -> None:
        if not self._pending_searched:
            return
        self.db.executemany(
            "INSERT INTO term_state VALUES (?, ?) ON CONFLICT(query) DO UPDATE SET last_searched=excluded.last_searched",
            [(k, when.isoformat(timespec="seconds")) for k in dict.fromkeys(self._pending_searched)])
        self.db.commit()
        self._pending_searched.clear()

    # ---------------- links found but not finished ----------------
    # A link enters the queue when a search finds it and leaves it when it has a
    # result (record, queue_drop). What is left belongs to a run that was cut short.
    def queue_put(self, cands, max_attempts: int = 2) -> None:
        """Remember found links that still need a result. A link already waiting keeps the time it was first found."""
        rows = []
        for c in cands:
            if not c.url:
                continue
            d = dataclasses.asdict(c)
            d["published"] = c.published.isoformat() if c.published else None
            d["extra"] = {k: v for k, v in (c.extra or {}).items() if isinstance(v, (str, int, float, bool))}
            if c.extra.get("since"):
                d["extra"]["since"] = c.extra["since"].isoformat()
            h = url_hash(c.url)
            rows.append((h, json.dumps(d), now_iso(), h, max_attempts))
        with self._lock:
            self.db.executemany(
                """INSERT OR IGNORE INTO queue(url_hash, data, added) SELECT ?, ?, ? WHERE NOT EXISTS
                   (SELECT 1 FROM links WHERE url_hash=? AND (status != 'failed' OR attempts >= ?))""", rows)
            self.db.commit()

    def queue_expire(self, max_hours: float, max_tries: int) -> list[tuple[str, str, bool]]:
        """Drop links found over `max_hours` ago or already started again `max_tries` times.
        Returns (title, url, too old) for each, so that the loss can be logged."""
        since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=max_hours)).isoformat(timespec="seconds")
        with self._lock:
            rows = self.db.execute("SELECT data, added < ? FROM queue WHERE added < ? OR tries >= ? ORDER BY added, rowid",
                                   (since, since, max_tries)).fetchall()
            self.db.execute("DELETE FROM queue WHERE added < ? OR tries >= ?", (since, max_tries))
            self.db.commit()
        return [(d["title"], d["url"], bool(old)) for d, old in ((json.loads(data), old) for data, old in rows)]

    def queue_waiting(self) -> list[dict]:
        """Links an interrupted run left behind (oldest first), as Candidate fields. They stay in the queue until
        they have a result."""
        with self._lock:
            rows = [json.loads(r[0]) for r in self.db.execute("SELECT data FROM queue ORDER BY added, rowid")]
        for d in rows:
            d["published"] = dt.datetime.fromisoformat(d["published"]) if d["published"] else None
            if d["extra"].get("since"):
                d["extra"]["since"] = dt.datetime.fromisoformat(d["extra"]["since"])
        return rows

    def queue_count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM queue").fetchone()[0]

    def queue_try(self, url: str) -> None:
        """Count a new start on a leftover link, before it: a page that brings the crawler down is given up on."""
        with self._lock:
            self.db.execute("UPDATE queue SET tries = tries + 1 WHERE url_hash=?", (url_hash(url),))
            self.db.commit()

    def queue_drop(self, url: str) -> None:
        """The link has been handled, so a later run should not fetch it again."""
        with self._lock:
            self.db.execute("DELETE FROM queue WHERE url_hash=?", (url_hash(url),))
            self.db.commit()

    # ---------------- feed cache ----------------
    def feed_cache(self, url: str) -> tuple[str | None, str | None]:
        row = self.db.execute("SELECT etag, modified FROM feed_cache WHERE url=?", (url,)).fetchone()
        return (row[0], row[1]) if row else (None, None)

    def set_feed_cache(self, url: str, etag: str | None, modified: str | None) -> None:
        """Held in memory until the run finishes, so a crashed, dry or cut-short
        run doesn't make the next run think the feed has nothing new."""
        self._pending_feed_cache[url] = (etag, modified)

    def commit_feed_cache(self) -> None:
        for url, (etag, modified) in self._pending_feed_cache.items():
            self.db.execute(
                "INSERT OR REPLACE INTO feed_cache(url,etag,modified) VALUES(?,?,?)", (url, etag, modified)
            )
        self.db.commit()
        self._pending_feed_cache.clear()

    def stats(self) -> dict[str, int]:
        return dict(self.db.execute("SELECT status, COUNT(*) FROM links GROUP BY status").fetchall())
