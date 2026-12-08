"""The wiki's article records, one row per article, in SQLite.

    <output_dir>/wiki_entries.db
      entries          raw path -> the model's reading of the article (JSON)
      topic_aliases    a merged topic's old name -> the topic it was merged into
      reviewed_topics  topics already checked for duplicates
      meta             small settings

Saving one article writes one row, so runs stay fast however large the
archive grows. (Earlier versions kept everything in .wiki_entries.json and
rewrote the whole file after every article; that file is imported once and
renamed to .wiki_entries.json.imported.)
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (raw TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS topic_aliases (alias TEXT PRIMARY KEY, topic TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reviewed_topics (topic TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def topic_key(topic: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(topic).lower()).strip("-")


class EntryStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ----- entries -----
    def all(self) -> dict[str, dict]:
        return {raw: json.loads(data) for raw, data in self.db.execute("SELECT raw, data FROM entries ORDER BY raw")}

    def put(self, raw: str, entry: dict) -> None:
        self.db.execute("INSERT OR REPLACE INTO entries VALUES (?, ?)",
                        (raw, json.dumps(entry, ensure_ascii=False, default=str)))
        self.db.commit()

    def put_many(self, items: dict[str, dict]) -> None:
        self.db.executemany("INSERT OR REPLACE INTO entries VALUES (?, ?)",
                            [(raw, json.dumps(e, ensure_ascii=False, default=str)) for raw, e in items.items()])
        self.db.commit()

    def delete(self, raws) -> None:
        self.db.executemany("DELETE FROM entries WHERE raw = ?", [(r,) for r in raws])
        self.db.commit()

    def count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM entries").fetchone()[0]

    def import_json(self, json_file: Path) -> int:
        """One-time move from the old .wiki_entries.json."""
        if not json_file.exists() or self.count():
            return 0
        data = json.loads(json_file.read_text(encoding="utf-8"))
        self.put_many(data)
        json_file.replace(json_file.with_name(json_file.name + ".imported"))
        return len(data)

    # ----- topics -----
    def aliases(self) -> dict[str, str]:
        return dict(self.db.execute("SELECT alias, topic FROM topic_aliases"))

    def add_alias(self, old: str, new: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO topic_aliases VALUES (?, ?)", (topic_key(old), new))
        # Anything that pointed at the old name now points at the new one.
        self.db.execute("UPDATE topic_aliases SET topic = ? WHERE topic = ?", (new, old))
        self.db.commit()

    def resolve_topic(self, topic: str) -> str:
        """A merged topic's old name -> the topic it lives on now."""
        seen = set()
        aliases = self.aliases()
        while topic_key(topic) in aliases and topic_key(topic) not in seen:
            seen.add(topic_key(topic))
            topic = aliases[topic_key(topic)]
        return topic

    def reviewed(self) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT topic FROM reviewed_topics")}

    def mark_reviewed(self, topics) -> None:
        self.db.executemany("INSERT OR IGNORE INTO reviewed_topics VALUES (?)", [(t,) for t in topics])
        self.db.commit()
