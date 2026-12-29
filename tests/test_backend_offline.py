"""Offline test of the Ollama / OpenAI-compatible (TensorFold) switch. No server needed."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from wiki import backend  # noqa: E402


class _Res:
    def __init__(self, data, status=200):
        self._data, self.status_code, self.text = data, status, str(data)

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def main() -> int:
    sent, ok = [], True

    def check(name, got, want):
        nonlocal ok
        ok &= got == want
        print(f"{'ok  ' if got == want else 'FAIL'} {name}: {got}")

    body = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": False, "keep_alive": "30m",
            "format": {"type": "object"}, "think": False,
            "options": {"temperature": 0, "seed": 42, "num_ctx": 16384, "num_predict": 123}}

    def post(url, timeout, json, headers=None):
        sent.append((url, json))
        if "chat_template_kwargs" in json and refuse[0]:
            return _Res({}, 400)
        return _Res({"choices": [{"message": {"content": '{"a": 1}'}, "finish_reason": finish[0]}]})

    refuse, finish = [False], ["stop"]
    backend.requests.post = post

    backend.use("ollama")
    backend.post("http://h:1/api/chat", body, 5)
    check("ollama url unchanged", sent[-1][0], "http://h:1/api/chat")
    check("ollama body unchanged", sent[-1][1], body)

    backend.use("openai")
    r = backend.post("http://h:1/api/chat", body, 5)
    url, j = sent[-1]
    check("openai url", url, "http://h:1/v1/chat/completions")
    check("max_tokens", j["max_tokens"], 123)
    check("seed and temperature", (j["seed"], j["temperature"]), (42, 0))
    check("no ollama-only fields", [k for k in ("keep_alive", "options", "format", "think") if k in j], [])
    check("json schema", j["response_format"]["json_schema"]["schema"], {"type": "object"})
    check("thinking off", j["chat_template_kwargs"], {"enable_thinking": False})
    check("reply shape", r.json(), {"message": {"role": "assistant", "content": '{"a": 1}'}, "done_reason": "stop"})
    finish[0] = "length"
    check("cut-off reply", backend.post("http://h:1/api/chat", body, 5).json()["done_reason"], "length")
    finish[0], refuse[0], n = "stop", True, len(sent)
    r = backend.post("http://h:1/api/chat", body, 5)
    check("retries without the thinking switch", (len(sent) - n, "chat_template_kwargs" in sent[-1][1]), (2, False))
    check("retry reply", r.json()["message"]["content"], '{"a": 1}')

    backend.requests.get = lambda url, timeout, headers=None: _Res({"data": [{"id": "m", "created": 1}]})
    check("digest known", backend.model_digest("http://h:1", "m").startswith("openai:"), True)
    check("digest unknown model", backend.model_digest("http://h:1", "other"), "")
    first = backend.model_digest("http://h:1", "m")
    backend.requests.get = lambda url, timeout, headers=None: _Res({"data": [{"id": "m", "created": 2}]})
    check("digest ignores the request time (`created`)", backend.model_digest("http://h:1", "m"), first)
    backend.requests.get = lambda url, timeout, headers=None: _Res({"data": [{"id": "m", "created": 2, "context_length": 4096}]})
    check("digest changes when the model's settings do", backend.model_digest("http://h:1", "m") != first, True)
    try:
        backend.use("nope")
        check("bad backend refused", False, True)
    except SystemExit:
        check("bad backend refused", True, True)
    # JSON was asked for and the reply does not parse: the model is shown it and asked once more, never for a cut-off reply
    def replies(*texts, reason="stop"):
        left, calls = list(texts), []

        def fake(url, timeout, json, headers=None):
            calls.append(json["messages"])
            return _Res({"choices": [{"message": {"content": left.pop(0)}, "finish_reason": reason}]})
        backend.requests.post = fake
        return calls

    backend.use("openai")
    text = lambda b=body: backend.post("http://h:1/api/chat", b, 5).json()["message"]["content"]  # noqa: E731
    calls = replies('{"a":":[1]}', '{"a": [1]}')
    check("broken JSON is repaired", (text(), len(calls), calls[1][-2]["content"]), ('{"a": [1]}', 2, '{"a":":[1]}'))
    check("the caller's messages are not changed", len(body["messages"]), 1)
    calls = replies('{"a":":[1]}', '{"a":":[2]}')
    check("asked once only, first reply kept", (text(), len(calls)), ('{"a":":[1]}', 2))
    calls = replies('{"a": [1, 2', reason="length")
    check("a cut-off reply is not asked again", (text(), len(calls)), ('{"a": [1, 2', 1))
    asks = {**body, "format": {"type": "object", "required": ["ok", "why"]}}
    calls = replies('{"type": "object", "properties": {"ok": false, "why": "x"}}', '{"ok": false, "why": "x"}')
    check("an answer wrapped in the schema is repaired", (text(asks), len(calls)), ('{"ok": false, "why": "x"}', 2))
    check("the missing fields are named", '{"ok": ..., "why": ...}' in calls[1][-1]["content"], True)
    calls = replies('{"ok": true}', '{"ok": true}')
    check("still incomplete: first reply kept", (text(asks), len(calls)), ('{"ok": true}', 2))
    calls = replies('{"ok": true, "why": "y"}')
    check("a complete reply is not asked again", (text(asks), len(calls)), ('{"ok": true, "why": "y"}', 1))
    calls = replies("plain words")
    check("plain text is left alone", (text({**body, "format": None}), len(calls)), ("plain words", 1))
    # a server that rejects a reply for not fitting the schema (502 structured_output_failed) gives a bad reply, not an error
    backend.use("openai")
    backend.requests.post = lambda url, timeout, json, headers=None: _Res(
        {"error": {"code": "structured_output_failed"}}, 502)
    bad = backend.post("http://h:1/api/chat", body, 30)
    check("schema failure is an empty reply", (bad.status_code, bad.json()["message"]["content"]), (200, ""))
    backend.requests.post = lambda url, timeout, json, headers=None: _Res({"error": {"code": "overloaded"}}, 502)
    check("other 502 stays an error", backend.post("http://h:1/api/chat", body, 30).status_code, 502)
    backend.use("ollama")
    # streaming: the text arrives in pieces, then the reason it stopped (an OpenAI server, then Ollama)
    class _Stream:
        status_code, encoding = 200, None

        def __init__(self, lines):
            self.lines = lines

        def raise_for_status(self):
            pass

        def iter_lines(self, decode_unicode=True):
            return iter(self.lines)

    sse = ['data: {"choices":[{"delta":{"role":"assistant"}}]}', "",
           'data: {"choices":[{"delta":{"content":"Hel"}}]}', 'data: {"choices":[{"delta":{"reasoning_content":"hmm"}}]}',
           'data: {"choices":[{"delta":{"content":"lo"},"finish_reason":"stop"}]}', "data: [DONE]"]
    seen = []
    backend.requests.post = lambda url, timeout, json, headers=None, stream=False: (seen.append((url, json, stream)) or _Stream(sse))
    backend.use("openai")
    got = list(backend.stream("http://h:1/api/chat", body, 30))
    check("openai stream text", [g for g in got if isinstance(g, str)], ["Hel", "lo"])
    check("openai stream ends with the reason", got[-1], {"done_reason": "stop"})
    check("openai stream asks for a stream", (seen[0][0], seen[0][1]["stream"], seen[0][2]), ("http://h:1/v1/chat/completions", True, True))
    nd = ['{"message":{"content":"Hi "},"done":false}', '{"message":{"content":"there"},"done":false}',
          '{"message":{"content":""},"done":true,"done_reason":"length"}']
    backend.requests.post = lambda url, timeout, json, stream=False: _Stream(nd)
    backend.use("ollama")
    got = list(backend.stream("http://h:1/api/chat", body, 30))
    check("ollama stream", ("".join(g for g in got if isinstance(g, str)), got[-1]), ("Hi there", {"done_reason": "length"}))
    backend.use("ollama")
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
