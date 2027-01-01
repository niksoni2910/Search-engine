"""Write one article as a Markdown file with YAML front matter (ready for llmwiki)."""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import unicodedata
from pathlib import Path

import yaml

from . import taxonomy

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def slugify(title: str, url: str, max_len: int = 70) -> str:
    text = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()[:max_len].strip("-")
    short = hashlib.sha1(url.encode("utf-8")).hexdigest()[:6]
    return f"{text or 'article'}-{short}"


def save_article(out_dir: Path, meta: dict, body: str, version: int = 1) -> Path:
    now = dt.datetime.now(IST)
    domain = meta.get("domain") or taxonomy.primary_domain(
        title=str(meta.get("title") or ""),
        business_lines=meta.get("npci_business_lines") or (),
        impact_areas=meta.get("impact_areas") or (),
        is_global=bool(meta.get("global")),
        source_type=str(meta.get("source_type") or ""),
        has_scam_contact=any(
            isinstance(c, dict) and c.get("category") == "scam_reported"
            for c in (meta.get("contacts") or ())
        ),
    )
    folder = out_dir / "raw" / taxonomy.domain_slug(domain) / f"{now:%Y}" / f"{now:%m}" / f"{now:%d}"
    folder.mkdir(parents=True, exist_ok=True)
    name = slugify(meta["title"], meta["url"]) + (f"-v{version}" if version > 1 else "")
    path = folder / f"{name}.md"
    extra = 1
    while path.exists():   # never overwrite an earlier file
        extra += 1
        path = folder / f"{name}-{extra}.md"

    clean_meta = {"domain": domain, **meta}
    clean_meta = {k: v for k, v in clean_meta.items() if v is not None and v != "" and v != []}
    front = yaml.safe_dump(clean_meta, allow_unicode=True, sort_keys=False, width=1000).strip()
    content = f"---\n{front}\n---\n\n# {clean_meta['title']}\n\n{body.strip()}\n"
    part = path.with_name(path.name + ".part")     # a run killed while writing leaves no half article behind
    part.write_text(content, encoding="utf-8")
    part.replace(path)
    return path


def find_saved(out_dir: Path, title: str, url: str) -> Path | None:
    """The file already saved for this article, if any. Looks through the whole archive, so it is only for
    links of an interrupted run, which may have been stopped between saving the file and recording it."""
    for path in (out_dir / "raw").rglob(f"{slugify(title, url)}.md"):
        try:
            meta = yaml.safe_load(path.read_text(encoding="utf-8").split("---\n", 2)[1]) or {}
        except (OSError, IndexError, yaml.YAMLError):
            continue
        if meta.get("url") == url:
            return path
    return None
