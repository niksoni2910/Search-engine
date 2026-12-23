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
    try:
        backend.use("nope")
        check("bad backend refused", False, True)
    except SystemExit:
        check("bad backend refused", True, True)
    backend.use("ollama")
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
