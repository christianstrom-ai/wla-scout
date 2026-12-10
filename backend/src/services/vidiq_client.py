"""Minimal MCP-klient mot vidIQ (https://mcp.vidiq.com/mcp) med API-nyckel.

Används av "Förfrågan från länk" för att låta vidIQ titta på en kortvideo
(Instagram, TikTok, YouTube Shorts), på samma sätt som Claude-scouten gör.
Nyckeln skapas på app.vidiq.com/account/settings/mcp och sätts som
VIDIQ_API_KEY i Render. Varje tittning kostar 10 vidIQ-krediter.
"""
from __future__ import annotations

import json
import time

import httpx

from ..config import settings

MCP_URL = "https://mcp.vidiq.com/mcp"
PROTOCOL = "2025-03-26"


class VidiqError(RuntimeError):
    pass


def is_configured() -> bool:
    return bool(settings.vidiq_api_key)


def _parse(resp: httpx.Response) -> dict:
    """Svaret kan vara ren JSON eller en SSE-ström med JSON i data:-rader."""
    ctype = resp.headers.get("content-type", "")
    if "text/event-stream" in ctype:
        last = None
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                try:
                    msg = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    continue
                if "result" in msg or "error" in msg:
                    last = msg
        if last is None:
            raise VidiqError("Tomt svar från vidIQ")
        return last
    return resp.json()


class Session:
    def __init__(self, api_key: str | None = None, client: httpx.Client | None = None):
        key = api_key or settings.vidiq_api_key
        if not key:
            raise VidiqError("VIDIQ_API_KEY saknas")
        self.client = client or httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))
        self.headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream"}
        self._id = 0
        self._init()

    def _post(self, method: str, params: dict | None = None, notify: bool = False) -> dict | None:
        body = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        if not notify:
            self._id += 1
            body["id"] = self._id
        r = self.client.post(MCP_URL, headers=self.headers, json=body)
        if r.status_code in (401, 403):
            raise VidiqError("vidIQ nekade nyckeln (kontrollera VIDIQ_API_KEY)")
        if notify:
            return None
        if r.status_code >= 400:
            raise VidiqError(f"vidIQ svarade {r.status_code}")
        sid = r.headers.get("mcp-session-id")
        if sid:
            self.headers["Mcp-Session-Id"] = sid
        msg = _parse(r)
        if "error" in msg:
            raise VidiqError(str(msg["error"].get("message") or msg["error"]))
        return msg.get("result") or {}

    def _init(self):
        self._post("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                  "clientInfo": {"name": "wla-scout", "version": "1.0"}})
        self.headers["MCP-Protocol-Version"] = PROTOCOL
        self._post("notifications/initialized", notify=True)

    def call(self, tool: str, args: dict) -> tuple[dict, list[dict]]:
        """Returnerar (json-del av svaret, bilder som [{mime, data}])."""
        res = self._post("tools/call", {"name": tool, "arguments": args}) or {}
        if res.get("isError"):
            text = " ".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
            raise VidiqError(text[:300] or "vidIQ-verktyget misslyckades")
        data: dict = res.get("structuredContent") or {}
        images = []
        for c in res.get("content", []):
            if c.get("type") == "text" and not data:
                try:
                    data = json.loads(c["text"])
                except (json.JSONDecodeError, TypeError):
                    data = {"text": c.get("text", "")}
            elif c.get("type") == "image" and c.get("data"):
                images.append({"mime": c.get("mimeType") or "image/jpeg", "data": c["data"]})
        return data, images

    def close(self):
        self.client.close()


WATCH_PROMPT = ("Describe briefly for an editor who wants to contact the person who posted this: "
                "1) the account handle and the person's first name if visible on screen or said, "
                "2) the story arc (situation -> turning point -> outcome) in 2-3 sentences, "
                "3) one concrete, touching moment or detail, "
                "4) filmed by the uploader (own voice/phone) or a repost/compilation?")


def watch(url: str, deadline_s: float = 110.0) -> dict:
    """Låter vidIQ titta på videon. Returnerar {text, duration, image:(mime,b64)|None}."""
    s = Session()
    try:
        data, images = s.call("vidiq_watch_shortform_content", {"url": url, "prompt": WATCH_PROMPT})
        job = data.get("mcpJobId")
        t0 = time.monotonic()
        while job and data.get("status") in (None, "inprogress", "queued", "pending") and not data.get("result"):
            if time.monotonic() - t0 > deadline_s:
                raise VidiqError("vidIQ hann inte titta klart")
            time.sleep(4)
            data, imgs = s.call("vidiq_job_poll", {"mcpJobId": job})
            images = imgs or images
        if data.get("status") in ("failed", "expired"):
            raise VidiqError("vidIQ kunde inte titta på videon")
        result = data.get("result") or {}
        text = result.get("analysisText") or data.get("text") or ""
        if not text:
            raise VidiqError("vidIQ gav inget svar")
        img = (images[0]["mime"], images[0]["data"]) if images else None
        return {"text": text, "duration": result.get("durationSeconds"), "image": img,
                "url": result.get("canonicalUrl")}
    finally:
        s.close()
