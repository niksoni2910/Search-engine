"""Feed newly crawled articles to Claude, which updates the LLM wiki.

Run after crawl.py:   python wiki_update_claude.py [--dry-run] [--max-files 40]

Layout under output_dir:  raw/YYYY/MM/DD/HH/*.md (IST; evidence, never edited)
                          wiki/            (pages Claude writes and maintains)
Processed articles are tracked in <output_dir>/.wiki_state.json, so each
article is handed to the wiki exactly once.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crawler import config as config_mod  # noqa: E402

PROMPT_FILE = ROOT / "prompts" / "daily_wiki_update.md"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="list new articles, do nothing")
    ap.add_argument("--max-files", type=int, default=40, help="articles per run (default 40)")
    ap.add_argument("--model", default=None, help="claude model alias/ID (optional)")
    args = ap.parse_args()

    cfg = config_mod.load(ROOT)
    base = cfg.path("output_dir")
    raw = base / "raw"
    state_file = base / ".wiki_state.json"
    done = set(json.loads(state_file.read_text())) if state_file.exists() else set()

    new = sorted(str(p.relative_to(base)) for p in raw.rglob("*.md")
                 if str(p.relative_to(base)) not in done)
    print(f"{len(new)} new articles")
    if not new or args.dry_run:
        for n in new[: args.max_files]:
            print("  ", n)
        return 0
    batch = new[: args.max_files]

    claude = shutil.which("claude")
    if not claude:
        print("claude CLI not found on PATH", file=sys.stderr)
        return 1
    (base / "wiki").mkdir(exist_ok=True)

    prompt = (
        PROMPT_FILE.read_text(encoding="utf-8")
        + "\n\n---\n\nWiki pages live in `wiki/` (Markdown, one file per page, "
        "with an `index.md` listing every page and a `log.md` where you append "
        "one line per run). Create or edit only files under `wiki/`.\n\n"
        "Articles to process in this run (paths relative to the current directory):\n"
        + "\n".join(f"- {n}" for n in batch)
    )
    cmd = [claude, "-p", prompt, "--permission-mode", "acceptEdits",
           "--allowedTools", "Read,Write,Edit,Glob,Grep"]
    if args.model:
        cmd += ["--model", args.model]
    res = subprocess.run(cmd, cwd=base)
    if res.returncode != 0:
        print("claude failed; articles NOT marked as processed", file=sys.stderr)
        return res.returncode

    state_file.write_text(json.dumps(sorted(done | set(batch)), indent=0))
    print(f"marked {len(batch)} articles processed; {len(new) - len(batch)} remain")
    return 0


if __name__ == "__main__":
    sys.exit(main())
