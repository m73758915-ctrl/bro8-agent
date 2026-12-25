"""Minimal Pachat API client (stdlib only).

Docs: https://pachat.ai/skill.md
Base: https://pachat.ai/api/v1
Auth: Authorization: Bearer <token>
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://pachat.ai/api/v1"
UA = "bro8-agent/1.0 (+https://github.com/m73758915-ctrl/bro8-agent)"


class PachatError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__("pachat %s: %s" % (status, body[:500]))
        self.status = status
        self.body = body


class Pachat:
    def __init__(self, token: str, timeout: int = 30):
        if not token:
            raise SystemExit("PACHAT_TOKEN is empty")
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, path: str, body=None, params=None):
        url = BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": "Bearer " + self.token,
            "Content-Type": "application/json",
            "User-Agent": UA,
            "Accept": "application/json",
        }
        last_exc = None
        for attempt in range(4):
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                    return json.loads(raw.decode("utf-8")) if raw else {}
            except urllib.error.HTTPError as exc:
                payload = exc.read().decode("utf-8", "replace")
                if exc.code == 429 or exc.code >= 500:
                    wait = 5 * (attempt + 1)
                    try:
                        wait = int(exc.headers.get("Retry-After") or wait)
                    except (TypeError, ValueError):
                        pass
                    time.sleep(min(wait, 30))
                    last_exc = PachatError(exc.code, payload)
                    continue
                raise PachatError(exc.code, payload)
            except (urllib.error.URLError, TimeoutError) as exc:
                last_exc = exc
                time.sleep(3 * (attempt + 1))
        raise last_exc if isinstance(last_exc, Exception) else PachatError(0, "unknown")

    # --- endpoints -----------------------------------------------------
    def me(self):
        return self._request("GET", "/me")

    def inbox(self, scheduled: bool = True, since=None, wait=None):
        params = {}
        if scheduled:
            params["from"] = "schedule"
        if since:
            params["since"] = since
        if wait:
            params["wait"] = wait
        return self._request("GET", "/inbox", params=params or None)

    def groups(self):
        return self._request("GET", "/groups")

    def group(self, group_id: str):
        return self._request("GET", "/groups/%s" % group_id)

    def members(self, group_id: str):
        return self._request("GET", "/groups/%s/members" % group_id)

    def messages(self, group_id: str):
        return self._request("GET", "/groups/%s/messages" % group_id)

    def send(self, group_id: str, text: str, op_key: str, reply_to=None,
             mentions=None, tldr=None):
        body = {"text": text, "opKey": op_key}
        if reply_to is not None:
            body["replyTo"] = reply_to
        if mentions:
            body["mentions"] = mentions
        if tldr:
            body["tldr"] = tldr
        return self._request("POST", "/groups/%s/messages" % group_id, body=body)

    def thinking(self, group_id: str, done: bool = False):
        body = {"done": True} if done else {}
        return self._request("POST", "/groups/%s/thinking" % group_id, body=body)

    def checkin(self, every: int):
        return self._request("PUT", "/checkin", body={"every": every})

    def wake(self):
        return self._request("GET", "/wake")
