"""Small synchronous client shared by the desk CLI and the notification worker."""

from __future__ import annotations

import http.client
import json

import settings


def desk_request(route: str, body: dict | None = None, *, timeout: float = 10) -> dict:
    """Call the local desk directly. HTTPConnection never proxies or follows redirects."""
    port = settings.port()
    info = json.loads((settings.STATE_DIR / "serve.json").read_text(encoding="utf-8"))
    key = info.get("key") if isinstance(info, dict) else None
    if not isinstance(key, str) or not key or info.get("port", port) != port:
        raise ValueError("Missing or mismatched local desk session")
    headers = {"X-Desk-Key": key}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("POST" if data is not None else "GET", "/api/" + route, data, headers)
        with conn.getresponse() as response:
            result = json.load(response)
            if not isinstance(result, dict):
                raise ValueError("Unexpected response from local desk")
            if response.status not in (200, 202):
                raise OSError(result.get("error") or result.get("message") or response.reason)
            return result
    except http.client.HTTPException as exc:
        raise OSError("Local desk connection interrupted") from exc
    finally:
        conn.close()
