"""Offline test of ask.py with a fake wiki_query. No Ollama needed."""
from __future__ import annotations

import io
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wiki import ask  # noqa: E402

FAKE = "Profile p. Dates: any.\n\nThe answer [1].\n\nSources:\n[1] 2026-12-10 - Title - Src - raw/x.md\n"


def run(argv_log, code=0):
    def fake_main(argv):
        argv_log.append(argv)
        print(FAKE, end="")
        return code
    ask.wiki_query.main = fake_main


def main() -> None:
    log: list = []
    run(log)

    # one question, sources shown or hidden
    out = io.StringIO()
    assert ask.ask("what changed?", {"sources": True}, out) == 0
    assert "The answer [1]." in out.getvalue() and "Sources:" in out.getvalue()
    out = io.StringIO()
    ask.ask("what changed?", {"sources": False}, out)
    assert "The answer [1]." in out.getvalue() and "Sources:" not in out.getvalue() and "raw/x.md" not in out.getvalue()

    # options become wiki_query flags, the question comes last
    assert ask.build_argv("q", {"date_from": "2026-12-01", "max_articles": 4, "fast": True, "output_dir": Path("d")}) == \
        ["--from", "2026-12-01", "--max-articles", "4", "--output-dir", "d", "--no-tree", "q"]
    assert ask.build_argv("q", {}) == ["q"]
    assert ask.build_argv("q", {"notes": False, "timing": True}) == ["--timing", "--no-notes", "q"]
    assert ask.build_argv("q", {"notes": True}) == ["q"]

    # exit code of the engine is returned (nothing found -> 1)
    run(log, code=1)
    assert ask.ask("q", {}, io.StringIO()) == 1
    run(log)

    # commands change settings
    opts = {"sources": True}
    out = io.StringIO()
    assert ask.command("/sources off", opts, out) and opts["sources"] is False
    assert ask.command("/fast on", opts, out) and opts["fast"] is True
    assert ask.command("/notes off", opts, out) and opts["notes"] is False
    assert ask.command("/from 2026-12-01", opts, out) and opts["date_from"] == "2026-12-01"
    ask.command("/from", opts, out)
    assert opts["date_from"] is None
    ask.command("/from not-a-date", opts, out)
    assert opts["date_from"] is None and "usage" in out.getvalue()
    ask.command("/articles 3", opts, out)
    assert opts["max_articles"] == 3
    ask.command("/articles 0", opts, out)
    assert opts["max_articles"] == 3
    out = io.StringIO()
    ask.command("/nonsense", opts, out)
    assert "unknown command" in out.getvalue()
    assert ask.command("/quit", opts, out) is False

    # interactive session: question, command, blank line, then quit
    log.clear()
    lines = iter(["why?", "/sources off", "", "again?", "/quit"])
    out = io.StringIO()
    assert ask.repl({"sources": True}, input_fn=lambda prompt: next(lines), out=out) == 0
    text = out.getvalue()
    assert [a[-1] for a in log] == ["why?", "again?"], log
    assert text.count("Sources:") == 1, "sources shown for the first answer only"

    # end of input leaves cleanly
    def eof(prompt):
        raise EOFError
    assert ask.repl({}, input_fn=eof, out=io.StringIO()) == 0

    # command line: question given -> one answer; --max-articles 0 rejected
    log.clear()
    assert ask.main(["--no-sources", "--from", "2026-12-01", "what", "changed?"]) == 0
    assert log == [["--from", "2026-12-01", "what changed?"]], log
    try:
        ask.main(["--max-articles", "0", "q"])
        raise AssertionError("expected a usage error")
    except SystemExit as e:
        assert e.code == 2
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
