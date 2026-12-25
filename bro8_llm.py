"""Groq chat client with OpenAI-style tool calling (stdlib only).

Groq's free tier is OpenAI-compatible. Model names on Groq change, so this
file asks the API which models the key can use instead of trusting a list
baked into the code: BRO8_MODELS (comma-separated) wins, otherwise the
preferred names that actually exist are used, in order, then anything else
that is a chat model.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

BASE = "https://api.groq.com/openai/v1"
ENDPOINT = BASE + "/chat/completions"
UA = "bro8-agent/1.0"

PREFERRED = [
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "llama-3.3-70b-versatile",
    "qwen/qwen3-32b",
    "moonshotai/kimi-k2-instruct",
    "llama-3.1-8b-instant",
    "llama3-70b-8192",
    "llama3-8b-8192",
]
SKIP_HINTS = ("whisper", "tts", "guard", "embed", "moderation", "playai")

_chain_cache = None
_working_model = None


class LLMError(RuntimeError):
    pass


def _get(path, key, timeout=30):
    req = urllib.request.Request(BASE + path, headers={
        "Authorization": "Bearer " + key, "User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def available_models(key):
    try:
        data = _get("/models", key)
        return [m.get("id") for m in (data.get("data") or []) if m.get("id")]
    except Exception:
        return []


def model_chain(key):
    """Ordered list of models to try."""
    global _chain_cache
    raw = os.environ.get("BRO8_MODELS", "").strip()
    if raw:
        return [m.strip() for m in raw.split(",") if m.strip()]
    if _chain_cache is not None:
        return _chain_cache
    available = available_models(key)
    chain = []
    for name in PREFERRED:
        if not available or name in available:
            chain.append(name)
    for name in available:
        if name in chain or any(hint in name.lower() for hint in SKIP_HINTS):
            continue
        chain.append(name)
    if not chain:
        chain = list(PREFERRED)
    _chain_cache = chain
    return chain


def _post(payload, key, timeout=120):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(ENDPOINT, data=data, method="POST", headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def chat(messages, tools=None, temperature=0.2, max_tokens=1600, key=None):
    """Return the assistant message dict: {role, content, tool_calls?}."""
    global _working_model
    key = key or os.environ.get("GROQ_API_KEY", "")
    if not key:
        raise LLMError("GROQ_API_KEY is empty")
    chain = model_chain(key)
    if _working_model in chain:  # start with whatever worked last time
        chain = [_working_model] + [m for m in chain if m != _working_model]
    errors = []
    for model in chain:
        payload = {"model": model, "messages": messages,
                   "temperature": temperature, "max_tokens": max_tokens}
        if model.startswith("openai/gpt-oss"):
            payload["reasoning_effort"] = os.environ.get("BRO8_REASONING_EFFORT", "low")
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        for attempt in range(2):
            try:
                data = _post(payload, key)
                choice = (data.get("choices") or [{}])[0]
                msg = choice.get("message") or {}
                msg.setdefault("role", "assistant")
                msg["_model"] = model
                _working_model = model
                return msg
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace")
                errors.append("%s %s: %s" % (model, exc.code, body[:200]))
                if exc.code == 429:
                    time.sleep(4)
                    continue
                break  # 400/404/413: this model is not usable, try the next
            except (urllib.error.URLError, TimeoutError) as exc:
                errors.append("%s network: %s" % (model, exc))
                time.sleep(2)
                break
    raise LLMError("all models failed: " + " | ".join(errors[-4:]))


def extract_json(text):
    """Pull the first JSON object out of a model answer."""
    if not text:
        return None
    text = text.strip()
    if text.startswith("```"):
        parts = text.split("```")
        if len(parts) > 1:
            text = parts[1]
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
