"""A web page for the news archive: ask questions and browse articles.

  python web/server.py                 http://127.0.0.1:8765 (opens the browser)
  python web/server.py --port 9000 --no-browser

Standard library only. It listens on this PC alone and has no login, so do not put it on a network
as it is. Answers come from wiki/query.py, run as its own process for each question, so the page gets
the same checks as the command line and a stopped question stops its model call too.
"""
from __future__ import annotations

import argparse
import codecs
import json
import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import closing
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crawler import config as config_mod  # noqa: E402
from crawler import logs  # noqa: E402
from wiki import update as wiki_update  # noqa: E402
from wiki.newsindex import read_article  # noqa: E402

LOG = logs.get("web")
PAGE = Path(__file__).with_name("index.html")
QUESTION_MAX = 500
HISTORY_MAX = 2_000_000     # bytes of one request; wiki/query.py uses as much of it as fits the context window
PAGE_SIZE = 30
AT_ONCE = 2                 # questions answered at the same time; the model server takes a few requests at once
MARK = "@@clarify "
FLAGS = {"npci": "a.npci_relevant=1", "law": "a.is_law=1", "scam": "a.is_scam=1"}
CARD = "a.id, a.title, a.date, a.source, a.url, a.topic, a.summary, a.npci_relevant, a.is_law, a.is_scam"
CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; "
       "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class BadRequest(ValueError):
    """The browser asked for something that makes no sense; the text is shown to the user."""


# ---------- the archive ----------
class Archive:
    def __init__(self, base: Path):
        self.base = base.resolve()

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(f"{(self.base / 'news_index.db').as_uri()}?mode=ro", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def overview(self) -> dict:
        with closing(self._open()) as db:
            n, first, last = db.execute("SELECT count(*), min(date), max(date) FROM articles").fetchone()
            stories = db.execute("SELECT count(*) FROM stories").fetchone()[0]
            domains = [r[0] for r in db.execute(
                "SELECT domain FROM places GROUP BY domain ORDER BY count(DISTINCT article_id) DESC")]
        return {"articles": n, "stories": stories, "first": first, "last": last, "domains": domains}

    def articles(self, text="", domain="", flag="", date_from="", date_to="", offset=0) -> dict:
        where, args, source, order = [], [], "articles a", "a.date DESC, a.rowid DESC"
        words = re.findall(r"\w+", text)[:12]
        if words:
            source = "articles_fts f JOIN articles a ON a.id = f.article_id"
            where.append("articles_fts MATCH ?")
            args.append(" ".join(f'"{w}"' for w in words[:-1]) + f' "{words[-1]}"*')
            order = "bm25(articles_fts), a.date DESC"
        if domain:
            where.append("a.id IN (SELECT article_id FROM places WHERE domain = ?)")
            args.append(domain)
        if flag:
            where.append(FLAGS[flag])
        if date_from:
            where.append("a.date >= ?")
            args.append(date_from)
        if date_to:
            where.append("a.date <= ?")
            args.append(date_to)
        cond = " WHERE " + " AND ".join(where) if where else ""
        with closing(self._open()) as db:
            total = db.execute(f"SELECT count(*) FROM {source}{cond}", args).fetchone()[0]
            rows = db.execute(f"SELECT {CARD} FROM {source}{cond} ORDER BY {order} LIMIT ? OFFSET ?",
                              [*args, PAGE_SIZE, offset]).fetchall()
        return {"total": total, "offset": offset, "items": [dict(r) for r in rows]}

    def by_raw(self, raw: str) -> dict | None:
        with closing(self._open()) as db:
            row = db.execute(f"SELECT {CARD} FROM articles a WHERE a.raw = ?", (raw,)).fetchone()
        return dict(row) if row else None

    def article(self, ident: str) -> dict | None:
        with closing(self._open()) as db:
            row = db.execute(f"SELECT {CARD}, a.raw, a.why, a.story_id FROM articles a WHERE a.id = ?", (ident,)).fetchone()
            if not row:
                return None
            item = dict(row)
            linked = [dict(r) for r in db.execute(
                "SELECT l.type, l.why, a.id, a.title, a.date, a.source, l.article_id = ? AS outgoing FROM links l "
                "JOIN articles a ON a.id = CASE WHEN l.article_id = ? THEN l.other_id ELSE l.article_id END "
                "WHERE l.article_id = ? OR l.other_id = ? ORDER BY a.date DESC", (ident,) * 4)]
            story = [dict(r) for r in db.execute(
                "SELECT id, title, date, source FROM articles WHERE story_id = ? AND id <> ? ORDER BY date DESC LIMIT 20",
                (item.pop("story_id"), ident))]
        path = (self.base / item.pop("raw")).resolve()
        body = ""
        if path.is_relative_to(self.base):          # the index names the file; never read outside the archive
            try:
                body = read_article(path)[1]
            except (OSError, ValueError):
                pass
        return {**item, "body": body, "links": linked, "story": story}


# ---------- asking ----------
def clean_day(value, name: str) -> str:
    value = str(value or "").strip()
    if value:
        try:
            value = date.fromisoformat(value).isoformat()
        except ValueError:
            raise BadRequest(f"The {name} date is not a date.") from None
    return value


def past_turns(ask: dict) -> list[dict]:
    """The conversation so far, reduced to what wiki/query.py reads."""
    turns = ask.get("history") or []
    if not isinstance(turns, list):
        raise BadRequest("The conversation did not arrive in a form the server understands.")
    return [{"question": str(t["question"])[:2000], "answer": str(t.get("answer") or "")[:20000],
             "sources": [str(x)[:300] for x in t.get("sources") or []][:8]}
            for t in turns if isinstance(t, dict) and t.get("question") and isinstance(t.get("sources") or [], list)]


def query_args(ask: dict) -> list[str]:
    """The browser's question as arguments of wiki/query.py. Nothing goes through a shell."""
    if not isinstance(ask, dict):
        raise BadRequest("The question did not arrive in a form the server understands.")
    question = " ".join(str(ask.get("question") or "").split())
    if not 2 <= len(question) <= QUESTION_MAX:
        raise BadRequest(f"Write a question of 2 to {QUESTION_MAX} characters.")
    out = ["--stream", *(["--history-stdin"] if past_turns(ask) else [])]
    for flag, key, name in (("--from", "from", "start"), ("--to", "to", "end")):
        if day := clean_day(ask.get(key), name):
            out += [flag, day]
    if about := str(ask.get("about") or ""):
        if not re.fullmatch(r"article-[0-9a-f]{16}", about):
            raise BadRequest("That article is not in the archive.")
        out += ["--about", about]
    out.append("--no-clarify" if about or ask.get("again") else "--clarify-json")     # ask back once only
    return [*out, "--", question]


class Reader:
    """Turns the text wiki/query.py prints into events for the page: found, meaning, note, text, clarify, source."""

    def __init__(self, lookup):
        self.lookup, self.part, self.held, self.source = lookup, "head", "", None

    def feed(self, text: str):
        self.held += text
        while True:
            if self.part == "start":            # after the header: an answer, or a question for the user
                self.held = self.held.lstrip("\n")
                if not self.held or MARK.startswith(self.held):
                    return
                if not self.held.startswith(MARK):
                    self.part = "answer"
            if self.part == "answer":
                yield from self._answer()
                if self.part == "answer":
                    return
            line, end, rest = self.held.partition("\n")
            if not end:
                return
            self.held = rest
            yield from self._line(line)

    def _answer(self):
        """Pass the answer on as it comes; keep back only what may be the start of the source list."""
        stop = "\nSources:\n"
        at = self.held.find(stop)
        if at >= 0:
            text, self.held, self.part = self.held[:at], self.held[at + len(stop):], "sources"
        else:
            keep = next((n for n in range(min(len(stop) - 1, len(self.held)), 0, -1) if self.held.endswith(stop[:n])), 0)
            text, self.held = self.held[:len(self.held) - keep], self.held[len(self.held) - keep:]
        if text:
            yield {"type": "text", "text": text}

    def _line(self, line: str):
        if self.part == "start":
            try:
                yield {"type": "clarify", **json.loads(line[len(MARK):])}
            except (ValueError, TypeError):
                pass
        elif self.part == "head":
            if line.startswith("Read as: "):
                yield {"type": "meaning", "text": line[len("Read as: "):]}
                return
            if line.startswith("Nothing relevant for "):
                yield {"type": "note", "text": line}
                return
            self.part = "start"
            if m := re.search(r"(\d+) candidates?\.", line):
                yield {"type": "found", "count": int(m[1])}
            else:                                       # no header: this is already the answer
                self.held = line + "\n" + self.held
        elif m := re.match(r"\[(\d+)\] (\S+) - (.*) - (raw/\S.*)$", line):
            if self.source:
                yield self.source
            self.source = {"type": "source", "n": int(m[1]), "date": m[2], "title": m[3], **(self.lookup(m[4]) or {})}
        elif self.source and line.strip().startswith("found by: "):
            self.source["found_by"] = line.strip()[len("found by: "):]

    def finish(self):
        """What is still held back when the output has ended."""
        if self.held and self.part != "sources":
            if self.part == "start" and self.held.startswith(MARK):
                yield from self._line(self.held)
            elif self.held.strip():
                yield {"type": "text", "text": self.held}
        elif self.held:
            line, self.held = self.held, ""
            yield from self._line(line)
        self.held = ""
        if self.source:
            done, self.source = self.source, None
            yield done


def why_failed(errors: str) -> str:
    if "request failed" in errors:
        return "The model server is not answering. Start it with start_neutrino.bat, wait until it is ready, and ask again."
    if "index is missing" in errors:
        return "There is no news index yet. Run scripts\\run_wiki_update.bat first."
    if "stopped early" in errors:
        return "The answer stopped early because the model server did not finish. Ask again."
    return "The question could not be answered. The server window has the details."


def answer(command: list[str], ask_args: list[str], lookup, history: list[dict] | None = None):
    """Events for one question; None now and then while the model works, so a closed page is noticed."""
    env_args = [sys.executable, "-X", "utf8", "-u"] if command[0].endswith(".py") else []
    proc = subprocess.Popen([*env_args, *command, *ask_args], cwd=ROOT, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    box: queue.Queue = queue.Queue()
    errors: list[bytes] = []

    def read_out():
        while chunk := proc.stdout.read1(4096):
            box.put(chunk)
        box.put(b"")

    def tell():
        try:
            with proc.stdin as pipe:
                pipe.write(json.dumps(history or []).encode("utf-8"))
        except OSError:
            pass                                    # it ended without reading them

    threading.Thread(target=tell, daemon=True).start()
    threads = [threading.Thread(target=read_out, daemon=True),
               threading.Thread(target=lambda: errors.append(proc.stderr.read()), daemon=True)]
    for t in threads:
        t.start()
    reader, decode = Reader(lookup), codecs.getincrementaldecoder("utf-8")("replace").decode
    try:
        while True:
            try:
                chunk = box.get(timeout=1)
            except queue.Empty:
                yield None
                continue
            if not chunk:
                break
            text = decode(chunk).replace("\r", "")
            yield from reader.feed(text)
        yield from reader.finish()
        code = proc.wait()
        threads[1].join(5)
        said = b"".join(errors).decode("utf-8", "replace")
        if code and not said.strip():       # nothing matched: said in the answer, not a failure
            code = 0
        for line in said.splitlines():
            if line.startswith("Warning: "):
                yield {"type": "note", "text": line[len("Warning: "):]}
        if code:
            LOG.error("a question failed, exit %s: %s", code, said.strip())
            print(said.strip(), file=sys.stderr)
            yield {"type": "error", "text": why_failed(said)}
        yield {"type": "done"}
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


# ---------- the server ----------
class Handler(BaseHTTPRequestHandler):
    server_version = "news"
    sys_version = ""

    def log_message(self, *args) -> None:       # questions stay out of the window
        pass

    def log_request(self, code="-", size="-") -> None:      # no query string: it holds what was searched for
        LOG.info("%s %s -> %s", self.command, self.path.partition("?")[0], getattr(code, "value", code))

    def _allowed(self) -> bool:
        """Only this PC's own page: another web site must not reach the server through the browser."""
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        origin = self.headers.get("Origin")
        return self.headers.get("Host") in hosts and (not origin or origin in {f"http://{h}" for h in hosts})

    def _head(self, code: int, kind: str, length: int | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()

    def _json(self, data, code: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._head(code, "application/json; charset=utf-8", len(body))
        self.wfile.write(body)

    def _guard(self, work) -> None:
        if not self._allowed():
            return self._json({"error": "Open the page from this PC."}, 403)
        try:
            work()
        except BadRequest as ex:
            self._json({"error": str(ex)}, 400)
        except sqlite3.Error as ex:
            LOG.error("archive: %s", ex)
            print(f"archive: {ex}", file=sys.stderr)
            self._json({"error": "The news index could not be read. Run scripts\\run_wiki_update.bat first."}, 503)
        except ConnectionError:
            pass                                    # the page was closed

    def do_GET(self) -> None:
        self._guard(self._get)

    def do_POST(self) -> None:
        self._guard(self._post)

    def _get(self) -> None:
        path, _, query = self.path.partition("?")
        asked = {k: v[0].strip() for k, v in parse_qs(query).items()}
        archive = self.server.archive
        if path == "/":
            body = PAGE.read_bytes()
            self._head(200, "text/html; charset=utf-8", len(body))
            self.wfile.write(body)
        elif path == "/api/status":
            self._json({**archive.overview(), "model": self.server.model, "model_ready": self.server.model_ready()})
        elif path == "/api/articles":
            flag, offset = asked.get("flag", ""), asked.get("offset", "0")
            if flag and flag not in FLAGS or not re.fullmatch(r"\d{1,7}", offset):
                raise BadRequest("Unknown filter.")
            self._json(archive.articles(asked.get("q", "")[:200], asked.get("domain", ""), flag,
                                        clean_day(asked.get("from"), "start"), clean_day(asked.get("to"), "end"), int(offset)))
        elif path == "/api/article":
            item = archive.article(asked.get("id", ""))
            self._json(item or {"error": "That article is not in the archive."}, 200 if item else 404)
        else:
            self._json({"error": "There is nothing here."}, 404)

    def _post(self) -> None:
        if self.path != "/api/ask":
            return self._json({"error": "There is nothing here."}, 404)
        size = self.headers.get("Content-Length") or ""
        if not size.isdigit() or int(size) > HISTORY_MAX:
            raise BadRequest("The conversation is too long. Start a new one.")
        try:
            asked = json.loads(self.rfile.read(int(size)))
            ask_args = query_args(asked)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise BadRequest("The question did not arrive in a form the server understands.") from None
        if not self.server.places.acquire(blocking=False):
            return self._json({"error": "Other questions are being answered. Try again in a moment."}, 429)
        started = time.monotonic()
        try:
            self._head(200, "application/x-ndjson; charset=utf-8")
            events = answer(self.server.command, ask_args, self.server.archive.by_raw, past_turns(asked))
            with closing(events):
                for event in events:
                    self.wfile.write((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8") if event else b"\n")
                    self.wfile.flush()
        finally:
            self.server.places.release()
            LOG.info("question closed after %.1f s (details in questions.log)", time.monotonic() - started)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False         # on Windows, True would let two servers share the port

    def __init__(self, port: int, base: Path, command: list[str], model: str = "", model_url: str = "", backend: str = ""):
        super().__init__(("127.0.0.1", port), Handler)
        self.archive, self.command, self.model = Archive(base), command, model
        self.probe = model_url.rstrip("/") + ("/v1/models" if backend == "openai" else "/api/tags") if model_url else ""
        self.places = threading.BoundedSemaphore(AT_ONCE)

    def model_ready(self) -> bool:
        try:
            return bool(self.probe) and requests.get(self.probe, timeout=2).status_code < 500
        except requests.RequestException:
            return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--profile", help="hardware profile from config/settings.yml")
    ap.add_argument("--no-browser", action="store_true", help="do not open the page")
    args = ap.parse_args(argv)
    cfg = config_mod.load(ROOT)
    logs.setup("web", cfg.path("log_dir"))
    os.environ.pop("NEWS_LOG_FILE", None)       # questions from the page go to questions.log
    name, profile = wiki_update.load_profile(cfg.settings, args.profile)
    command = [str(ROOT / "wiki" / "query.py"), "--profile", name]
    try:
        server = Server(args.port, cfg.path("output_dir"), command, profile["model"], profile["url"], profile.get("backend", ""))
    except OSError as ex:
        print(f"Port {args.port} cannot be used ({ex}). Is the page already running? Otherwise try --port.", file=sys.stderr)
        return 1
    where = f"http://127.0.0.1:{args.port}"
    LOG.info("started at %s with profile %s", where, name)
    print(f"Finance News Assistant: {where}   (Ctrl+C stops it)", flush=True)
    if not args.no_browser:
        webbrowser.open(where)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        LOG.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
