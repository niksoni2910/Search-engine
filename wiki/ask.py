"""Ask questions about the saved news articles from the command line.

  python ask.py "What did the RBI change in its final directions?"   one question, then exit
  python ask.py                                                      interactive: ask many questions
  python ask.py --no-sources "..."                                   answer only, without the source list

Answers come from the local wiki index (run run_wiki_update.bat first); nothing is sent to
the internet. Inside the interactive session, type /help for the commands.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crawler import config as config_mod  # noqa: E402
from crawler import logs  # noqa: E402
from wiki import query as wiki_query  # noqa: E402

HELP = """Type a question and press Enter. A question may follow on from the ones before it ("and HDFC?"). Commands:
  /sources on|off     show or hide the source list under each answer
  /from YYYY-MM-DD    only articles from this date (/from alone clears it)
  /to YYYY-MM-DD      only articles up to this date (/to alone clears it)
  /articles N         how many articles to read per question
  /fast on|off        skip the tree walk: fewer model calls, quicker, less thorough
  /notes on|off       read each long document for the question first (slower, more accurate; on)
  /timing on|off      print the model calls and seconds of each stage after an answer
  /show               list the settings in use
  /new                forget the conversation so far and start another
  /help               this text
  /quit               leave (Ctrl-D works too)"""


def split_answer(text: str) -> tuple[str, str]:
    """(header + answer, source list) of wiki_query's output."""
    head, sep, sources = text.partition("\nSources:\n")
    return head.rstrip(), (sep + sources).strip("\n") if sep else ""


def build_argv(question: str, opts: dict) -> list[str]:
    argv = []
    for flag, key in (("--profile", "profile"), ("--model", "model"), ("--url", "url"),
                      ("--from", "date_from"), ("--to", "date_to"), ("--max-articles", "max_articles")):
        if opts.get(key) not in (None, ""):
            argv += [flag, str(opts[key])]
    if opts.get("output_dir"):
        argv += ["--output-dir", str(opts["output_dir"])]
    if opts.get("fast"):
        argv.append("--no-tree")
    if opts.get("timing"):
        argv.append("--timing")
    if opts.get("notes") is False:
        argv.append("--no-notes")
    if opts.get("cache") is False:
        argv.append("--no-cache")
    if opts.get("about"):
        argv += ["--about", str(opts["about"])]
    if opts.get("stream"):
        argv.append("--stream")
    if opts.get("no_clarify"):
        argv.append("--no-clarify")
    elif opts.get("ask_user"):
        argv.append("--clarify-json")      # the question comes back as one line; this file asks it
    return argv + [question]


MARK = "@@clarify "


def split_clarify(text: str) -> tuple[str, dict | None]:
    """(output without the marker line, the question to ask or None)."""
    keep, clar = [], None
    for line in text.splitlines():
        if line.startswith(MARK):
            try:
                clar = json.loads(line[len(MARK):])
            except ValueError:
                pass
        else:
            keep.append(line)
    return "\n".join(keep), clar


def put_question(clar: dict, question: str, out, input_fn) -> tuple[str, str | None] | None:
    """Ask what the engine could not decide. Returns (question to use, article id to read), or None
    when the user skips it."""
    print("\n" + clar["text"], file=out)
    choices = clar.get("choices") or []
    try:
        if clar.get("kind") == "detail":
            more = input_fn("> ").strip()
            return (f"{question} {more}", None) if more else None
        if len(choices) == 1:
            print(f"  {choices[0]['label']}", file=out)
            return (question, choices[0]["id"]) if input_fn("Yes or no [y/N]: ").strip().lower() in ("y", "yes") else None
        for n, c in enumerate(choices, 1):
            print(f"  {n}. {c['label']}", file=out)
        pick = input_fn(f"Number 1-{len(choices)}, or Enter to skip: ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if pick.isdigit() and 1 <= int(pick) <= len(choices):
        return question, choices[int(pick) - 1]["id"]
    return None


class Live:
    """Stands in for stdout while an answer is written: text goes to `out` as it arrives, except the line
    that carries a question for the user (kept in `clar`) and, with sources off, the source list.
    Only the start of a line that might be one of those is held back, until it is clear it is not."""
    SOURCES = "Sources:"

    def __init__(self, out, sources: bool = True):
        self.out, self.sources = out, sources
        self.line = ""          # the start of the current line, held back
        self.passing = False    # this line is ordinary text and is written straight through
        self.clar, self.cut = None, False

    def _held(self) -> bool:
        return MARK.startswith(self.line) or self.line.startswith(MARK) or (not self.sources and self.SOURCES.startswith(self.line))

    def _put(self, text: str) -> None:
        if not self.cut:
            self.out.write(text)

    def write(self, text: str) -> int:
        for ch in text:
            if self.passing:
                self._put(ch)
                self.passing = ch != "\n"
                continue
            self.line += ch
            if ch == "\n":
                line, self.line = self.line, ""
                if line.startswith(MARK):
                    try:
                        self.clar = json.loads(line[len(MARK):])
                    except ValueError:
                        pass
                elif not self.sources and line.strip() == self.SOURCES:
                    self.cut = True
                else:
                    self._put(line)
            elif not self._held():
                self._put(self.line)
                self.line, self.passing = "", True
        if hasattr(self.out, "flush"):
            self.out.flush()
        return len(text)

    def isatty(self) -> bool:                       # the real output decides whether the answer can be typed out
        return bool(getattr(self.out, "isatty", lambda: False)())

    def flush(self) -> None:
        pass

    def finish(self) -> None:
        if self.line and not self.line.startswith(MARK):
            self._put(self.line)
        self.line = ""


def run_query(question: str, opts: dict) -> int:
    past = opts.get("history")
    return wiki_query.main(build_argv(question, opts), **({"history": past} if past else {}))


def understood(question: str) -> str:
    """The question as the engine read it: a follow-up with its subject filled in."""
    return wiki_query.LAST.get("question") or question


def remember(history: list[dict]) -> None:
    """Keep the exchange just finished for the next question. The model is sent as many of the newest as fit."""
    last = dict(wiki_query.LAST)
    if last.get("question"):
        history.append(last)


def ask(question: str, opts: dict, out=sys.stdout, input_fn=input) -> int:
    """Answer one question. Returns wiki_query's exit code (0 = answered). When the archive does not
    clearly cover the question and the session can ask, one question is put to the user first.
    On a terminal the answer is shown as it is written (opts["stream"] overrides)."""
    live = opts.get("stream")
    if live is None:
        live = bool(getattr(out, "isatty", lambda: False)())
    if live:
        opts = {**opts, "stream": True}
        shown = Live(out, opts.get("sources", True))
        with contextlib.redirect_stdout(shown):
            code = run_query(question, opts)
        shown.finish()
        if shown.clar and not opts.get("no_clarify"):
            again = put_question(shown.clar, understood(question), out, input_fn)
            if again is None:
                print(wiki_query.guardrails.NOT_FOUND, file=out)
                return 0
            question, about = again
            return ask(question, {**opts, "about": about, "no_clarify": True}, out, input_fn)
        return code
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = run_query(question, opts)
    text, clar = split_clarify(buf.getvalue())
    if clar and not opts.get("no_clarify"):      # asked once only
        again = put_question(clar, understood(question), out, input_fn)
        if again is None:
            print(wiki_query.guardrails.NOT_FOUND, file=out)
            return 0
        question, about = again
        return ask(question, {**opts, "about": about, "no_clarify": True}, out, input_fn)
    body, sources = split_answer(text)
    print(body, file=out)
    if sources and opts.get("sources", True):
        print("\n" + sources, file=out)
    return code


def command(line: str, opts: dict, out=sys.stdout) -> bool:
    """Handle a /command. Returns False when the session should end."""
    word, _, arg = line.strip().partition(" ")
    arg = arg.strip()
    word = word.lower()
    if word in ("/quit", "/exit", "/q"):
        return False
    if word == "/help":
        print(HELP, file=out)
    elif word == "/show":
        shown = {k: v for k, v in opts.items() if k != "history" and (v not in (None, "", False) or k == "sources")}
        print(", ".join(f"{k}={v}" for k, v in sorted(shown.items())) or "default settings", file=out)
    elif word in ("/sources", "/fast", "/timing", "/notes"):
        if arg.lower() not in ("on", "off"):
            print(f"usage: {word} on|off", file=out)
        else:
            opts[word[1:]] = arg.lower() == "on"
            print(f"{word[1:]} is {arg.lower()}", file=out)
    elif word in ("/from", "/to"):
        key = "date_from" if word == "/from" else "date_to"
        try:
            if arg:
                import datetime as dt
                dt.date.fromisoformat(arg)
        except ValueError:
            print(f"usage: {word} YYYY-MM-DD", file=out)
            return True
        opts[key] = arg or None
        print(f"{word[1:]} " + (arg if arg else "cleared"), file=out)
    elif word == "/articles":
        if arg.isdigit() and int(arg) >= 1:
            opts["max_articles"] = int(arg)
            print(f"reading {arg} articles per question", file=out)
        else:
            print("usage: /articles N  (N of 1 or more)", file=out)
    else:
        print(f"unknown command {word}; type /help", file=out)
    return True


def repl(opts: dict, input_fn=input, out=sys.stdout) -> int:
    try:  # arrow keys and history, where the platform has readline
        import readline  # noqa: F401
    except ImportError:
        pass
    opts.setdefault("ask_user", True)
    history = opts.setdefault("history", [])
    print("Ask about the saved news articles. /help for commands, /quit to leave.", file=out)
    while True:
        try:
            line = input_fn("\nask> ").strip()
        except (EOFError, KeyboardInterrupt):
            print(file=out)
            return 0
        if not line:
            continue
        if line.lower() == "/new":
            history.clear()
            print("new conversation", file=out)
            continue
        if line.startswith("/"):
            if not command(line, opts, out):
                return 0
            continue
        try:
            wiki_query.LAST.clear()
            ask(line, {**opts, "about": None}, out, input_fn)
            remember(history)
        except KeyboardInterrupt:
            print("\n(cancelled)", file=out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                 epilog="With no question, an interactive session starts.")
    ap.add_argument("question", nargs="*", help="question to answer; leave out for an interactive session")
    ap.add_argument("--no-sources", action="store_true", help="print the answer without the source list")
    ap.add_argument("--fast", action="store_true", help="skip the tree walk (fewer model calls)")
    ap.add_argument("--no-notes", dest="notes", action="store_false",
                    help="do not take notes from each long document first (quicker, less accurate)")
    ap.add_argument("--no-cache", dest="cache", action="store_false", help="ask the model again instead of reusing saved replies")
    ap.add_argument("--timing", action="store_true", help="print the model calls and seconds of each stage")
    ap.add_argument("--from", dest="date_from", help="only articles from this date (YYYY-MM-DD)")
    ap.add_argument("--to", dest="date_to", help="only articles up to this date (YYYY-MM-DD)")
    ap.add_argument("--max-articles", type=int, help="articles to read per question (default 8)")
    ap.add_argument("--profile", help="hardware profile from config/settings.yml")
    ap.add_argument("--model", help="Ollama model override")
    ap.add_argument("--url", help="Ollama URL override")
    ap.add_argument("--output-dir", type=Path, help="override output_dir from settings.yml")
    args = ap.parse_args(argv)
    if args.max_articles is not None and args.max_articles < 1:
        ap.error("--max-articles must be at least 1")
    opts = {"sources": not args.no_sources, "fast": args.fast, "timing": args.timing, "notes": args.notes, "cache": args.cache, "date_from": args.date_from,
            "date_to": args.date_to, "max_articles": args.max_articles, "profile": args.profile,
            "model": args.model, "url": args.url, "output_dir": args.output_dir}
    if args.question:
        opts["ask_user"] = sys.stdin.isatty() and sys.stdout.isatty()
        return ask(" ".join(args.question), opts)
    return repl(opts)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logs.question_log(config_mod.load(ROOT).path("log_dir"))
    sys.exit(main())
