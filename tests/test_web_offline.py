"""Offline test of the web page's server: a small made-up archive and a stand-in for wiki/query.py. No model needed."""
from __future__ import annotations

import http.client
import json
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "web"))

import server as web  # noqa: E402

A, B, C = (f"article-{c * 16}" for c in "abc")
OUT = ("Profile p. Dates: any. Names: UPI. 7 candidates.\n\nThe cap is ₹5 lakh [1].\n\n- Sources: two [2]\n\nSources:\n"
       "[1] 2026-12-10 - UPI cap - raised - Src - raw/a.md\n    found by: names: UPI\n    https://ex.com/a\n"
       "[2] 2026-12-11 - Gone - Src - raw/gone.md\n    found by: linked\n")
FAKE = '''import sys, time, json
q = sys.argv[-1]
w = sys.stdout.buffer
if q == "slow":
    w.write("Profile p. 1 candidates.\\n\\n".encode()); w.flush(); time.sleep(60)
elif q == "broken":
    print("Ollama request failed at http://x: refused", file=sys.stderr); sys.exit(1)
elif q == "which":
    w.write(("Profile p. 3 candidates.\\n\\n@@clarify " + json.dumps({"kind": "confirm", "text": "Mean this?", "choices": [{"label": "L", "id": "x"}]}) + "\\n").encode())
elif q == "past":
    w.write(("Read as: the whole question\\n" + "Nothing relevant for 2026-12-01; looking at earlier articles, newest first.\\nProfile p. 1 candidates.\\n\\n" + sys.stdin.buffer.read().decode()).encode())
elif q == "nothing":
    w.write(b"Profile p. 0 candidates.\\n\\nThe news archive has nothing.\\n"); w.flush(); sys.exit(1)
elif q == "args":
    w.write(("Profile p. 0 candidates.\\n\\n" + json.dumps(sys.argv[1:])).encode())
else:
    w.write(OUT.encode("utf-8"))
'''


def parse(text: str, size: int) -> list[dict]:
    reader = web.Reader(lambda raw: {"id": A, "title": "UPI cap - raised"} if raw == "raw/a.md" else None)
    events = [e for i in range(0, len(text), size) for e in reader.feed(text[i:i + size])]
    return events + list(reader.finish())


def main() -> None:
    # The output is read the same way however it is cut up on its way here.
    for size in (1, 2, 3, 7, 50, 5000):
        ev = parse(OUT, size)
        assert ev[0] == {"type": "found", "count": 7}
        assert "".join(e["text"] for e in ev if e["type"] == "text").rstrip() == "The cap is ₹5 lakh [1].\n\n- Sources: two [2]", size
        one, two = (e for e in ev if e["type"] == "source")
        assert (one["n"], one["id"], one["title"], one["found_by"]) == (1, A, "UPI cap - raised", "names: UPI")
        assert two["n"] == 2 and "id" not in two
        clar = parse('Profile p. 2 candidates.\n\n@@clarify {"kind": "detail", "text": "Which?"}\n', size)
        assert [e["type"] for e in clar] == ["found", "clarify"] and clar[1]["text"] == "Which?", size
        assert "".join(e.get("text", "") for e in parse("Profile p. 0 candidates.\n\nNot found: nothing.\n", size)).strip() == "Not found: nothing."

    for bad in ({}, {"question": "x"}, {"question": "x" * 501}, {"question": "ok ok", "from": "soon"},
                {"question": "ok ok", "about": "--profile"}, ["ok"]):
        try:
            web.query_args(bad)
            raise AssertionError(bad)
        except web.BadRequest:
            pass
    assert web.query_args({"question": "--model evil"}) == ["--stream", "--clarify-json", "--", "--model evil"]

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        base = Path(tmp) / "inbox"
        (base / "raw").mkdir(parents=True)
        (base / "raw/a.md").write_text("---\ntitle: UPI cap\n---\nBody ₹5 <b>lakh</b>", encoding="utf-8")
        (Path(tmp) / "secret.md").write_text("---\nt: 1\n---\nSECRET", encoding="utf-8")
        db = sqlite3.connect(base / "news_index.db")
        db.executescript("""
            CREATE TABLE articles(id, raw, title, date, source, url, topic, summary, why, npci_relevant, is_law, is_scam, story_id);
            CREATE TABLE places(article_id, domain, topic); CREATE TABLE stories(id, title);
            CREATE TABLE links(article_id, other_id, type, why, source);
            CREATE VIRTUAL TABLE articles_fts USING fts5(title, summary, topic, why, names, article_id UNINDEXED);""")
        for i, raw, title, date, npci, story in ((A, "raw/a.md", "UPI cap raised", "2026-12-10", 1, 1),
                                                 (B, "../secret.md", "Bank fined", "2026-12-11", 0, 1),
                                                 (C, "raw/none.md", "UPI scam", "2026-12-12", 0, 2)):
            db.execute("INSERT INTO articles VALUES(?,?,?,?,'Src','https://ex.com','T','S','',?,0,0,?)", (i, raw, title, date, npci, story))
            db.execute("INSERT INTO places VALUES(?,?,'T')", (i, "Payments" if "UPI" in title else "Policy"))
            db.execute("INSERT INTO articles_fts VALUES(?,'S','T','','',?)", (title, i))
        db.execute("INSERT INTO links VALUES(?,?,'follows up','why','m')", (C, A))
        db.commit()
        db.close()
        fake = Path(tmp) / "fake.py"
        fake.write_text(f"# -*- coding: utf-8 -*-\nOUT = {OUT!r}\n{FAKE}", encoding="utf-8")
        srv = web.Server(0, base, [str(fake)], "m")
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def call(method, path, body=None, headers=None):
            con = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            con.request(method, path, json.dumps(body) if body is not None else None, headers or {})
            r = con.getresponse()
            data = r.read().decode("utf-8")
            con.close()
            return r.status, data

        def ask(question, **more):
            status, data = call("POST", "/api/ask", {"question": question, **more})
            return [json.loads(x) for x in data.splitlines() if x.strip()] if status == 200 else (status, data)

        ids = lambda q: [a["id"] for a in json.loads(call("GET", "/api/articles?" + q)[1])["items"]]  # noqa: E731
        assert ids("") == [C, B, A] and ids("q=upi") and set(ids("q=upi")) == {A, C}
        assert ids("q=%22%20OR%20*%20(") == ids("q=or") == []          # search operators are only words
        assert ids("flag=npci") == [A] and ids("domain=Policy") == [B] and ids("from=2026-12-11&to=2026-12-11") == [B]
        assert ids("offset=1") == [B, A]
        assert call("GET", "/api/articles?flag=x")[0] == call("GET", "/api/articles?from=x")[0] == 400
        one = json.loads(call("GET", f"/api/article?id={A}")[1])
        assert one["body"] == "Body ₹5 <b>lakh</b>" and [x["id"] for x in one["links"]] == [C] and [x["id"] for x in one["story"]] == [B]
        assert "raw" not in one and not one["links"][0]["outgoing"]
        assert json.loads(call("GET", f"/api/article?id={B}")[1])["body"] == ""      # a path outside the archive is not read
        assert call("GET", "/api/article?id=zz")[0] == call("GET", "/../config/settings.yml")[0] == 404
        assert json.loads(call("GET", "/api/status")[1])["articles"] == 3
        assert "<title>Finance News Assistant" in call("GET", "/")[1]

        # another web site, or a name pointed at this PC, is turned away
        assert call("GET", "/api/status", headers={"Host": "evil.example"})[0] == 403
        assert call("POST", "/api/ask", {"question": "hello"}, {"Origin": "https://evil.example"})[0] == 403

        ev = ask("What is the cap?")
        assert [e["type"] for e in ev if e["type"] != "text"] == ["found", "source", "source", "done"]
        assert "₹5 lakh" in "".join(e.get("text", "") for e in ev)
        assert [e["type"] for e in ask("which")] == ["found", "clarify", "done"]
        assert "start_neutrino.bat" in next(e for e in ask("broken") if e["type"] == "error")["text"]
        assert ask("x")[0] == 400
        sent = json.loads("".join(e.get("text", "") for e in ask("args", about=A, **{"from": "2026-12-01"})))
        assert sent == ["--stream", "--from", "2026-12-01", "--about", A, "--no-clarify", "--", "args"], sent

        # the conversation reaches the engine whole, however long, and the question as understood comes back
        turns = [{"question": f"q{n} ₹", "answer": "a" * 3000, "sources": ["T (2026-12-10)"], "junk": 1} for n in range(100)]
        ev = ask("past", history=turns)
        assert [e["type"] for e in ev[:3]] == ["meaning", "note", "found"] and ev[0]["text"] == "the whole question"
        got = json.loads("".join(e["text"] for e in ev if e["type"] == "text"))
        assert len(got) == 100 and got[7] == {k: turns[7][k] for k in ("question", "answer", "sources")}
        assert "--history-stdin" in web.query_args({"question": "and it?", "history": turns})
        assert ask("hello", history="x")[0] == 400
        assert [e["type"] for e in ask("nothing")] == ["found", "text", "done"]

        # a page that is closed frees its place, and stops the process behind it
        cons = []
        for _ in range(web.AT_ONCE):
            con = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            con.request("POST", "/api/ask", json.dumps({"question": "slow"}))
            cons.append((con, con.getresponse()))
        assert ask("hello")[0] == 429
        for con, r in cons:
            r.close()
            con.close()
        for _ in range(40):
            time.sleep(0.25)
            if not isinstance(ask("hello"), tuple):
                break
        else:
            raise AssertionError("closed pages still hold their places")
        srv.shutdown()
        srv.server_close()
    print("web page: all checks passed")


if __name__ == "__main__":
    main()
