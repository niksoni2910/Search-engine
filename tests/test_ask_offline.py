"""Offline test of ask.py with a fake wiki_query. No Ollama needed."""
from __future__ import annotations

import io
import json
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


def follow_ups() -> None:
    """A question that leans on the conversation is completed; anything doubtful is left as typed."""
    from wiki import clarify
    past = [{"question": "Why was Acme fined?", "answer": "Late filing. [1]", "sources": ["Acme fined (2026-12-10)"]}]
    said: list = []

    def model(reply):
        def call(url, model, num_ctx, system, user, *rest):
            said.append(user)
            if isinstance(reply, Exception):
                raise reply
            return reply
        clarify._request_json = call
    real = clarify._request_json
    try:
        ask_it = lambda q, h=past, ctx=8000: clarify.complete_question("u", "m", ctx, q, h)  # noqa: E731
        model({"refers_back": True, "question": "Why was Beta fined?"})
        assert ask_it("and Beta?") == "Why was Beta fined?"
        assert "Late filing." in said[-1] and "[1]" not in said[-1] and "Articles used: Acme fined" in said[-1]
        assert ask_it("and that one?") == "and that one?"                    # Beta was never mentioned: not trusted
        assert ask_it("and Beta?", []) == "and Beta?"
        model({"refers_back": False, "question": "Something else"})
        assert ask_it("Who runs Gamma?") == "Who runs Gamma?"
        for bad in ({}, {"refers_back": True, "question": ""}, ValueError("x")):
            model(bad)
            assert ask_it("and Beta?") == "and Beta?"
        many = [{"question": f"q{n}", "answer": "word " * 100} for n in range(50)]
        text = clarify.conversation(many, 2000)
        assert len(text) <= 2000 and "q49" in text and "q0\n" not in text and text.index("q48") < text.index("q49")
    finally:
        clarify._request_json = real
    masked = ask.wiki_query.clean_history([{"question": "call 9876543210", "answer": "a"}, {"x": 1}, "y"])
    assert len(masked) == 1 and "9876543210" not in masked[0]["question"]

    # the interactive session passes the earlier exchanges on, until /new
    seen: list = []
    real_main = ask.wiki_query.main

    def engine(argv, history=None):
        seen.append([t["question"] for t in history or []])
        ask.wiki_query.LAST.update(question=argv[-1].upper(), answer="A")
        print("Profile p. Dates: any.\n\nA")
        return 0
    ask.wiki_query.main = engine
    lines = iter(["one", "two", "/new", "three", "/quit"])
    try:
        ask.repl({"stream": False}, input_fn=lambda *_: next(lines), out=io.StringIO())
    finally:
        ask.wiki_query.main = real_main
    assert seen == [[], ["ONE"], []], seen


def main() -> None:
    follow_ups()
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

    # not clearly covered: the user is asked once, the answer decides what is read next
    import json
    choice = {"kind": "choice", "text": "Which do you mean?",
              "choices": [{"label": "the trading suspension", "id": "a1"}, {"label": "the SEBI probe", "id": "a2"}]}
    calls: list = []
    def fake_clar(argv):
        calls.append(argv)
        if "--about" in argv or "--no-clarify" in argv:
            print(FAKE, end="")
        else:
            print("@@clarify " + json.dumps(choice))
        return 0
    ask.wiki_query.main = fake_clar
    seen_prompts: list = []
    def say(n):
        def f(prompt):
            seen_prompts.append(prompt); return n
        return f
    out = io.StringIO()
    ask.ask("SpiceJet?", {"ask_user": True, "sources": False}, out, say("2"))
    assert "Which do you mean?" in out.getvalue() and "1. the trading suspension" in out.getvalue()
    assert "@@clarify" not in out.getvalue() and "The answer [1]." in out.getvalue()
    assert "--clarify-json" in calls[0] and calls[1][:3] == ["--about", "a2", "--no-clarify"], calls
    out = io.StringIO(); calls.clear()
    ask.ask("SpiceJet?", {"ask_user": True}, out, say(""))                       # Enter: skipped
    assert "Not found" in out.getvalue() and len(calls) == 1
    out = io.StringIO(); calls.clear()
    ask.ask("SpiceJet?", {"ask_user": True}, out, say("9"))                      # not a choice
    assert "Not found" in out.getvalue() and len(calls) == 1
    choice = {"kind": "detail", "text": "Which company do you mean?"}
    calls.clear(); out = io.StringIO()
    ask.ask("what happened?", {"ask_user": True, "sources": False}, out, lambda p: "SpiceJet")
    assert calls[1][-1] == "what happened? SpiceJet" and "--no-clarify" in calls[1], calls
    choice = {"kind": "confirm", "text": "Do you mean this?", "choices": [{"label": "the suspension", "id": "a1"}]}
    calls.clear(); out = io.StringIO()
    ask.ask("SpiceJet?", {"ask_user": True, "sources": False}, out, lambda p: "y")
    assert "--about" in calls[1] and "a1" in calls[1]
    calls.clear(); out = io.StringIO()
    ask.ask("SpiceJet?", {"ask_user": True}, out, lambda p: (_ for _ in ()).throw(EOFError()))   # no one to answer
    assert "Not found" in out.getvalue()
    assert "--clarify-json" not in ask.build_argv("q", {}) and "--no-clarify" in ask.build_argv("q", {"no_clarify": True})
    run(log)

    # command line: question given -> one answer; --max-articles 0 rejected
    log.clear()
    ask.sys.stdin = io.StringIO()                                                # not a terminal: nothing is asked
    assert ask.main(["--no-sources", "--from", "2026-12-01", "what", "changed?"]) == 0
    assert log == [["--from", "2026-12-01", "what changed?"]], log
    try:
        ask.main(["--max-articles", "0", "q"])
        raise AssertionError("expected a usage error")
    except SystemExit as e:
        assert e.code == 2
    # live answer: text reaches the terminal as it is written; the marker line and (if off) sources are held back
    class Tty(io.StringIO):
        def isatty(self):
            return True

    def live_main(argv):
        log.append(argv)
        print("Profile p.\n\nThe answer", end="", flush=True)
        print(" [1].", end="", flush=True)
        print("\n\nSources:\n[1] 2026-12-10 - Title - Src - raw/x.md")
        return 0
    ask.wiki_query.main = live_main
    log.clear(); out = Tty()
    ask.ask("q", {}, out)
    assert "--stream" in log[0] and out.getvalue().startswith("Profile p.\n\nThe answer [1].") and "Sources:" in out.getvalue()
    log.clear(); out = Tty()
    ask.ask("q", {"sources": False}, out)
    assert "Sources" not in out.getvalue() and out.getvalue().endswith("[1].\n\n"), repr(out.getvalue())
    log.clear(); out = io.StringIO()
    ask.ask("q", {}, out)                                       # not a terminal: the old buffered path
    assert "--stream" not in log[0]

    def live_clar(argv):
        print("Profile p.\n\n@@clarify " + json.dumps({"kind": "detail", "text": "Which company?"}))
        return 0
    ask.wiki_query.main = live_clar
    out = Tty()
    ask.ask("q", {"ask_user": True}, out, lambda p: "")
    assert "@@clarify" not in out.getvalue() and "Which company?" in out.getvalue() and "Not found" in out.getvalue()
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
