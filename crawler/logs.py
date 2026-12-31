"""A log file for every run, in a folder per task under the log_dir of settings.yml:

  logs/crawler/       each crawl (set up in crawl.py)
  logs/wiki_update/   each wiki update: everything it prints, with times
  logs/questions/     each question asked: what was read, sentences left out, outcome, seconds
                      (an ask.py session is one run, so one file)
  logs/web/           each start of the web page: requests and failures
  logs/eval/          each eval: what it prints, and beside it a _questions file for what it asked

A file is named by the date, time and process of the run, and each folder keeps its newest KEEP
files. A file is written only after an entry point has asked for it, so imports and tests stay silent.
"""
from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path

KEEP = 200      # run files per task folder; the oldest are removed
_RUN_FILE = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]_*.log"

logging.getLogger("task").addHandler(logging.NullHandler())


def get(task: str) -> logging.Logger:
    return logging.getLogger(f"task.{task}")


def run_file(task: str, log_dir: Path) -> Path:
    """The log file of this run: <log_dir>/<task>/<date>_<time>_<process>.log. Old runs are cleared out."""
    folder = Path(log_dir).resolve() / task
    folder.mkdir(parents=True, exist_ok=True)
    for old in sorted(folder.glob(_RUN_FILE), reverse=True)[KEEP - 1:]:      # names sort by time
        try:
            old.unlink()
        except OSError:
            pass                        # still open in another process: next time
    return folder / f"{time.strftime('%Y-%m-%d_%H-%M-%S')}_{os.getpid()}.log"


def setup(task: str, log_dir: Path, path: str | Path = "") -> logging.Logger:
    """Send the `task` logger to this run's file (or to `path`). Asking again changes nothing."""
    log = get(task)
    if any(isinstance(h, logging.FileHandler) for h in log.handlers):
        return log
    path = Path(path) if path else run_file(task, log_dir)
    h = logging.FileHandler(path, encoding="utf-8", delay=True)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(h)
    log.setLevel(logging.INFO)
    log.propagate = False
    return log


def close(task: str) -> None:
    for h in [h for h in get(task).handlers if isinstance(h, logging.FileHandler)]:
        h.close()
        get(task).removeHandler(h)


class _Tee:
    """Passes output through unchanged and logs it a complete line at a time."""

    def __init__(self, stream, log: logging.Logger, level: int):
        self.stream, self.log, self.level, self.held = stream, log, level, ""

    def write(self, text: str) -> int:
        n = self.stream.write(text)
        *lines, self.held = (self.held + text).split("\n")
        for line in lines:
            if line.strip():
                self.log.log(self.level, "%s", line.rstrip())
        return n

    def __getattr__(self, name: str):
        return getattr(self.stream, name)


def run_logged(task: str, log_dir: Path, main) -> int:
    """Run `main`, with everything it prints also in this run's log, then how it ended and how long it took."""
    path = run_file(task, log_dir)
    log = setup(task, log_dir, path)
    if task == "eval":      # the questions it asks, each in its own process, go into one file beside its log
        os.environ["NEWS_LOG_FILE"] = str(path.with_name(f"{path.stem}_questions.log"))
    log.info("started: %s", " ".join(sys.argv))
    out, err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = _Tee(out, log, logging.INFO), _Tee(err, log, logging.WARNING)
    started, ended = time.monotonic(), "stopped"
    try:
        code = main()
        ended = f"finished, exit {code}"
        return code
    except SystemExit as ex:
        ended = f"finished, exit {ex.code}"
        raise
    except KeyboardInterrupt:
        ended = "stopped by the user"
        raise
    except BaseException:
        ended = "crashed"
        log.exception("unhandled error")
        raise
    finally:
        for tee in (sys.stdout, sys.stderr):
            if getattr(tee, "held", "").strip():
                log.log(tee.level, "%s", tee.held.rstrip())
        sys.stdout, sys.stderr = out, err
        log.info("%s after %.1f s", ended, time.monotonic() - started)
        close(task)


def question_log(log_dir: Path) -> None:
    """For the entry points that answer questions. An eval names the file, so its questions stay apart."""
    setup("questions", log_dir, os.environ.get("NEWS_LOG_FILE", ""))
