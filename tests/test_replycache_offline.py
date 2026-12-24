"""Offline test of the model reply cache. No Ollama needed."""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from wiki import backend, replycache  # noqa: E402


class _Res:
    status_code = 200

    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def main() -> int:
    calls, reply, digest = [], {"message": {"content": "answer"}}, ["d1"]

    def post(url, timeout, json, headers=None):
        calls.append(json)
        return _Res(reply)

    backend.requests.post = post
    backend.requests.get = lambda url, timeout, headers=None: _Res({"models": [{"name": "m:latest", "digest": digest[0]}]})
    ok = True

    def check(name, got, want):
        nonlocal ok
        ok &= got == want
        print(f"{'ok  ' if got == want else 'FAIL'} {name}: {got}")

    def ask(text, **extra):
        body = {"model": "m", "messages": [{"role": "user", "content": text}], **extra}
        return replycache.post("u", body, 1).json()["message"]["content"]

    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "wiki" / "cache.db"
        ask("q"), ask("q")
        check("off by default", len(calls), 2)
        check("keep_alive is sent", calls[0]["keep_alive"], replycache.KEEP_ALIVE)
        replycache.use(db, "u", "m")
        calls.clear()
        check("same request answered twice", (ask("q"), ask("q")), ("answer", "answer"))
        check("model asked once", (len(calls), replycache.hits), (1, 1))
        ask("another")
        check("another request is asked", len(calls), 2)
        digest[0] = "d2"
        replycache.use(db, "u", "m")
        ask("q")
        check("re-pulled model is asked again", len(calls), 3)
        reply["done_reason"] = "length"
        ask("cut"), ask("cut")
        check("cut-off reply is not saved", len(calls), 5)
        del reply["done_reason"]
        ask("json", format={}), ask("json", format={})
        check("broken JSON reply is not saved", len(calls), 7)
        replycache.use(None)
        ask("q")
        check("switched off", len(calls), 8)
        # streaming: pieces as they come, saved when complete, and shared with post()
        pieces = [["Hel", "lo ", "there", {"done_reason": "stop"}]]
        backend.stream = lambda url, body, timeout: iter(pieces[0])
        replycache.use(db, "u", "m")
        body = {"model": "m", "messages": [{"role": "user", "content": "streamed"}]}
        check("stream gives the pieces", list(replycache.stream("u", body, 1)), ["Hel", "lo ", "there"])
        calls.clear()
        check("stream saved: post reuses it", replycache.post("u", body, 1).json()["message"]["content"], "Hello there")
        check("no model call for it", len(calls), 0)
        check("stream replays a saved reply in one piece", list(replycache.stream("u", body, 1)), ["Hello there"])
        cut = {"model": "m", "messages": [{"role": "user", "content": "cut stream"}]}
        pieces[0] = ["Half", {"done_reason": "length"}]
        list(replycache.stream("u", cut, 1))
        pieces[0] = ["Whole", {"done_reason": "stop"}]
        check("a cut-off stream is not saved", list(replycache.stream("u", cut, 1)), ["Whole"])
    print("ALL TESTS PASSED" if ok else "TESTS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
