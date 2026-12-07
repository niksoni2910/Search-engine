"""SQLite store: which links we've already handled, recent titles, and tier rotation state."""
from __future__ import annotations

import datetime as dt
import difflib
import hashlib
import re
import sqlite3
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


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(db_path)
        self._pending_cursor: dict[str, int] = {}
        self._pending_feed_cache: dict[str, tuple] = {}
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS links (
                url_hash   TEXT PRIMARY KEY,
                url        TEXT,
                title      TEXT,
                norm_title TEXT,
                status     TEXT,      -- saved / partial / filtered / old / duplicate / blocked / failed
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
            CREATE TABLE IF NOT EXISTS feed_cache (
                url      TEXT PRIMARY KEY,
                etag     TEXT,
                modified TEXT
            );
            """
        )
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

    def record(self, url: str, status: str, title: str = "", reason: str = "", saved_path: str = "") -> None:
        h, ts = url_hash(url), now_iso()
        row = self.db.execute("SELECT attempts FROM links WHERE url_hash=?", (h,)).fetchone()
        attempts = (row[0] if row else 0) + (1 if status == "failed" else 0)
        self.db.execute(
            """INSERT INTO links(url_hash,url,title,norm_title,status,reason,attempts,saved_path,first_seen,updated)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(url_hash) DO UPDATE SET
                 title=COALESCE(NULLIF(excluded.title,''),links.title),
                 norm_title=COALESCE(NULLIF(excluded.norm_title,''),links.norm_title),
                 status=excluded.status, reason=excluded.reason, attempts=excluded.attempts,
                 saved_path=excluded.saved_path, updated=excluded.updated""",
            (h, clean_url(url), title, norm_title(title), status, reason, attempts, saved_path, ts, ts),
        )
        self.db.commit()

    def similar_title(self, title: str, threshold: float, window_days: int) -> str | None:
        """Return the URL of an already-saved story whose title is very similar, if any."""
        nt = norm_title(title)
        if len(nt) < 20:
            return None
        since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=window_days)).isoformat()
        rows = self.db.execute(
            "SELECT url, norm_title FROM links WHERE status IN ('saved','partial') AND first_seen >= ?",
            (since,),
        ).fetchall()
        for url, other in rows:
            if other and difflib.SequenceMatcher(None, nt, other).ratio() >= threshold:
                return url
        return None

    # ---------------- tiers ----------------
    def tier_due(self, tier: str, every_hours: float) -> bool:
        row = self.db.execute("SELECT last_run FROM tier_state WHERE tier=?", (tier,)).fetchone()
        if not row or not row[0]:
            return True
        last = dt.datetime.fromisoformat(row[0])
        # 5-minute grace so an hourly job that starts a bit early still counts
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
