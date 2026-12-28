"""Which local model server the wiki talks to: Ollama (default) or an OpenAI-compatible one (TensorFold).

Every caller builds an Ollama-style chat request and reads `reply.json()["message"]["content"]`. With the
`openai` backend `post()` turns that request into `/v1/chat/completions` and the reply back into the Ollama
shape, so nothing else changes. Chosen per hardware profile in settings.yml (`backend: openai`); `use()` is
called by `update.load_profile`.

What does not carry over: `num_ctx` (an OpenAI-style server fixes the context when it starts, e.g.
`tensorfold start --context N`), `keep_alive` (the server stays loaded) and Ollama's own options.
The key is read from TENSORFOLD_API_KEY when set.
"""
from __future__ import annotations

import json
import os

import requests

kind = "ollama"


def use(name: str | None) -> None:
    global kind
    name = (name or "ollama").lower()
    if name not in ("ollama", "openai"):
        raise SystemExit(f"unknown backend {name!r} in settings.yml (use ollama or openai)")
    kind = name


def _headers() -> dict:
    key = os.environ.get("TENSORFOLD_API_KEY") or os.environ.get("OPENAI_API_KEY")
    return {"Authorization": f"Bearer {key}"} if key else {}


class _Reply:
    """A `requests` response whose json() has the Ollama shape."""

    def __init__(self, res: requests.Response):
        self._res = res
        self.status_code = res.status_code
        self.text = res.text

    def raise_for_status(self) -> None:
        self._res.raise_for_status()

    def json(self) -> dict:
        choice = (self._res.json().get("choices") or [{}])[0]
        content = (choice.get("message") or {}).get("content") or ""
        return {"message": {"role": "assistant", "content": content},
                "done_reason": "length" if choice.get("finish_reason") == "length" else "stop"}


class _Unusable:
    """Stands in for a reply the server could not produce in the asked shape (empty text, so the caller sees a bad
    reply and retries or falls back, as it does for any other malformed reply)."""
    status_code = 200
    text = ""

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return {"message": {"role": "assistant", "content": ""}, "done_reason": "stop"}


def _structured_failed(res: requests.Response) -> bool:
    """Some servers (Strata) check a reply against the JSON schema and answer 502 `structured_output_failed`
    when the model's text does not fit. That is a bad model reply, not a broken server."""
    return res.status_code == 502 and "structured_output_failed" in (res.text or "")


def _openai_body(body: dict) -> dict:
    opts = body.get("options") or {}
    out = {"model": body["model"], "messages": body["messages"], "stream": False}
    if "temperature" in opts:
        out["temperature"] = opts["temperature"]
    if "seed" in opts:
        out["seed"] = opts["seed"]
    if "num_predict" in opts:
        out["max_tokens"] = opts["num_predict"]
    if body.get("format"):
        out["response_format"] = {"type": "json_schema",
                                  "json_schema": {"name": "reply", "schema": body["format"], "strict": True}}
    think = body.get("think", False)
    out["chat_template_kwargs"] = {"enable_thinking": bool(think)}
    if isinstance(think, str):
        out["reasoning_effort"] = think
    return out


def post(url: str, body: dict, timeout: int):
    """Send an Ollama-style chat request (`url` ends in /api/chat) to whichever server is in use."""
    if kind == "ollama":
        return requests.post(url, timeout=timeout, json=body)
    base = url[:-len("/api/chat")] if url.endswith("/api/chat") else url
    payload = _openai_body(body)
    res = requests.post(f"{base}/v1/chat/completions", timeout=timeout, json=payload, headers=_headers())
    if res.status_code == 400 and "chat_template_kwargs" in payload:
        # a model with no thinking switch refuses the setting: ask again without it
        payload.pop("chat_template_kwargs")
        payload.pop("reasoning_effort", None)
        res = requests.post(f"{base}/v1/chat/completions", timeout=timeout, json=payload, headers=_headers())
    if _structured_failed(res):
        return _Unusable()
    return _Reply(res)


def stream(url: str, body: dict, timeout: int):
    """Like `post`, but yields the reply's text as the server writes it, then {"done_reason": ...}.
    Yields plain strings for text and one final dict. Only `message.content` is passed on, never reasoning."""
    if kind == "ollama":
        res = requests.post(url, timeout=timeout, json={**body, "stream": True}, stream=True)
        res.raise_for_status()
        reason = "stop"
        for line in res.iter_lines(decode_unicode=True):
            if not line:
                continue
            part = json.loads(line)
            text = (part.get("message") or {}).get("content") or ""
            if text:
                yield text
            if part.get("done"):
                reason = part.get("done_reason") or "stop"
        yield {"done_reason": reason}
        return
    base = url[:-len("/api/chat")] if url.endswith("/api/chat") else url
    payload = {**_openai_body(body), "stream": True}
    res = requests.post(f"{base}/v1/chat/completions", timeout=timeout, json=payload, headers=_headers(), stream=True)
    if res.status_code == 400 and "chat_template_kwargs" in payload:
        payload.pop("chat_template_kwargs")        # a model with no thinking switch refuses the setting
        payload.pop("reasoning_effort", None)
        res = requests.post(f"{base}/v1/chat/completions", timeout=timeout, json=payload, headers=_headers(), stream=True)
    res.encoding = "utf-8"
    res.raise_for_status()
    reason = "stop"
    for line in res.iter_lines(decode_unicode=True):
        if not line or not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        choice = (json.loads(data).get("choices") or [{}])[0]
        text = (choice.get("delta") or {}).get("content") or ""
        if text:
            yield text
        if choice.get("finish_reason"):
            reason = "length" if choice["finish_reason"] == "length" else "stop"
    yield {"done_reason": reason}


def model_digest(url: str, model: str) -> str:
    """Identifies the loaded model for the reply cache; "" when unknown."""
    try:
        if kind == "ollama":
            res = requests.get(f"{url}/api/tags", timeout=10)
            res.raise_for_status()
            for m in res.json()["models"]:
                if m["name"] in (model, f"{model}:latest"):
                    return m["digest"]
        else:
            res = requests.get(f"{url}/v1/models", timeout=10, headers=_headers())
            res.raise_for_status()
            for m in res.json()["data"]:
                if m["id"] == model:
                    # `created` is the time of the request on some servers (TensorFold): left in, every call
                    # would give a new identity and the reply cache could never be reused
                    return "openai:" + json.dumps({k: v for k, v in m.items() if k != "created"}, sort_keys=True)
    except (requests.RequestException, KeyError, TypeError, ValueError):
        pass
    return ""
