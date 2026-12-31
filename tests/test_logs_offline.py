"""The run logs: every run writes its own file, output is unchanged, and imports stay silent."""
from __future__ import annotations

import contextlib
import io
import logging
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crawler import logs  # noqa: E402
from wiki import query as wiki_query  # noqa: E402


def read(folder: Path, pattern: str = "*.log") -> str:
    return "".join(p.read_text(encoding="utf-8") for p in sorted(folder.glob(pattern)))


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)

        def work() -> int:
            print("read 2 articles")
            print("half a ", end="")
            print("line")
            print("something odd", file=sys.stderr)
            return 1

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            assert logs.run_logged("demo", base, work) == 1
        assert out.getvalue() == "read 2 articles\nhalf a line\n" and err.getvalue() == "something odd\n"
        text = read(base / "demo")
        for part in ("started:", "read 2 articles", "half a line", "WARNING", "something odd", "finished, exit 1 after"):
            assert part in text, (part, text)

        def broken() -> int:
            raise KeyError("boom")

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                logs.run_logged("demo", base, broken)
            except KeyError:
                pass
        text = read(base / "demo")
        assert "Traceback" in text and "crashed after" in text, text

        # Each run has its own file, and the oldest go once a folder holds KEEP.
        for n in range(3):
            (base / "old").mkdir(exist_ok=True)
            (base / "old" / f"2026-01-0{n + 1}_00-00-00_1.log").write_text("x", encoding="utf-8")
        (base / "old" / "notes.txt").write_text("not a run", encoding="utf-8")
        real, logs.KEEP = logs.KEEP, 3
        logs.run_file("old", base)
        logs.KEEP = real
        left = sorted(p.name for p in (base / "old").iterdir())
        assert left == ["2026-01-02_00-00-00_1.log", "2026-01-03_00-00-00_1.log", "notes.txt"], left

        # An eval names one file for what it asks, apart from real questions.
        def evaluate() -> int:
            logs.question_log(base)
            assert wiki_query._check_sentence("Zomato made Rs 99 crore [1].", ["Zomato made Rs 211 crore."]) is None
            logs.close("questions")
            return 0

        with contextlib.redirect_stdout(io.StringIO()):
            logs.run_logged("eval", base, evaluate)
        del os.environ["NEWS_LOG_FILE"]
        text = read(base / "eval", "*_questions.log")
        assert "left out" in text and "99" in text and not (base / "questions").exists(), text
    assert logs.get("web").handlers == [] and logging.getLogger("task").handlers
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
