"""Write one article as a Markdown file with YAML front matter (ready for llmwiki)."""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import unicodedata
from pathlib import Path

import yaml

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def slugify(title: str, url: str, max_len: int = 70) -> str:
    text = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()[:max_len].strip("-")
    short = hashlib.sha1(url.encode("utf-8")).hexdigest()[:6]
    return f"{text or 'article'}-{short}"


def save_article(out_dir: Path, meta: dict, body: str, version: int = 1) -> Path:
    now = dt.datetime.now(IST)
    folder = out_dir / "raw" / f"{now:%Y}" / f"{now:%m}" / f"{now:%d}" / f"{now:%H}"
    folder.mkdir(parents=True, exist_ok=True)
    name = slugify(meta["title"], meta["url"]) + (f"-v{version}" if version > 1 else "")
    path = folder / f"{name}.md"
    extra = 1
    while path.exists():   # never overwrite an earlier file
        extra += 1
        path = folder / f"{name}-{extra}.md"

    meta = {k: v for k, v in meta.items() if v is not None and v != "" and v != []}
    front = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False, width=1000).strip()
    content = f"---\n{front}\n---\n\n# {meta['title']}\n\n{body.strip()}\n"
    path.write_text(content, encoding="utf-8")
    return path
