"""Groq chat client with OpenAI-style tool calling (stdlib only).

Groq's free tier is OpenAI-compatible, so this file is small on purpose.
If a model is rate-limited we fall back to the next one in BRO8_MODEL_CHAIN.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

ENDPOINT = "https://api.groq.com/openai/v1/chat/completions"
UA = "bro8-agent/1.0"

DEFAULT_CHAIN = ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"]


class LLMError(RuntimeError):
    pass


def model_chain():
    raw = os.environ.get("BRO8_MODELS", "").strip()
    if raw:
        return [m.strip() for m in raw.split(",") if m.strip()]
    return list(DEFAULT_CHAIN)


def _post(payload, key, timeout=90):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        ENDPOINT,
        data=data,
        method="POST",
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "User-Agent": UA,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def chat(messages, tools=None, temperature=0.2, max_tokens=1600, key=None):
    """Return the assistant message dict: {role, content, tool_calls?}."""
    key = key or os.environ.get("GROQ_API_KEY", "")
    if not key:
        raise LLMError("GROQ_API_KEY is empty")
    errors = []
    for model in model_chain():
        payload = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        for attempt in range(3):
            try:
                data = _post(payload, key)
                choice = (data.get("choices") or [{}])[0]
                msg = choice.get("message") or {}
                msg.setdefault("role", "assistant")
                msg["_model"] = model
                return msg
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace")
                errors.append("%s %s: %s" % (model, exc.code, body[:300]))
                if exc.code == 429:
                    time.sleep(5 * (attempt + 1))
                    continue
                if exc.code in (400, 404, 413):
                    break  # model or payload problem: try the next model
                time.sleep(2)
            except (urllib.error.URLError, TimeoutError) as exc:
                errors.append("%s network: %s" % (model, exc))
                time.sleep(2)
    raise LLMError("all models failed: " + " | ".join(errors[-3:]))


def extract_json(text):
    """Pull the first JSON object out of a model answer."""
    if not text:
        return None
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```")[1]
        if text.startswith("json"):
            text = text[4:]
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:i + 1])
                except json.JSONDecodeError:
                    return None
    return None
