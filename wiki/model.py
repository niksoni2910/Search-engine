"""One structured call to the local model server (Ollama or an OpenAI-compatible one)."""
from __future__ import annotations

import json

from wiki import replycache
from wiki import update as wiki_update


TIMEOUT = 240  # seconds to wait for a reply; a server that hangs should fail in minutes, not ten


def request_json(url: str, model: str, num_ctx: int, system: str, user: str,
                  think: bool | str, schema: dict, num_predict: int) -> dict:
    response = replycache.post(f"{url}/api/chat", timeout=TIMEOUT, body={
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "format": schema,
        "stream": False,
        "think": think,
        "options": {**wiki_update.MODEL_OPTIONS, "num_ctx": num_ctx, "num_predict": num_predict},
    })
    response.raise_for_status()
    result = json.loads(response.json()["message"]["content"])
    if not isinstance(result, dict):
        raise ValueError("Ollama returned a non-object JSON response")
    return result
