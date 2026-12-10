"""Förfrågan från länk: hämta det som går att få fram om en video som någon i
teamet hittat själv (TikTok, Instagram, YouTube, Facebook) och låt Claude föreslå
de tre engelska raderna till förfrågningsmallen.

Metadata hämtas utan inloggning:
- TikTok och YouTube via deras öppna oEmbed-adresser (bildtext, konto, bild).
- YouTube-beskrivning via YouTube Data API om YOUTUBE_API_KEY finns.
- Instagram/Facebook via sidans og:-taggar. De kan ibland stoppas av en
  inloggningsvägg; då returneras bara konto/plattform och teamet fyller i resten.
"""
from __future__ import annotations

import base64
import html
import json
import re
from urllib.parse import quote, urlparse

import httpx

from ..config import settings

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
TIMEOUT = httpx.Timeout(6.0, connect=4.0)


def detect_platform(url: str) -> str | None:
    host = (urlparse(url).hostname or "").lower()
    if host.endswith("tiktok.com"):
        return "tiktok"
    if host.endswith("instagram.com"):
        return "instagram"
    if host.endswith("youtube.com") or host == "youtu.be":
        return "youtube"
    if host.endswith("facebook.com") or host == "fb.watch":
        return "facebook"
    return None


def youtube_id(url: str) -> str | None:
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else None


def _og(page: str) -> dict:
    out = {}
    for m in re.finditer(r'<meta[^>]+>', page, re.I):
        tag = m.group(0)
        p = re.search(r'(?:property|name)=["\']([^"\']+)["\']', tag, re.I)
        c = re.search(r'content=["\']([^"\']*)["\']', tag, re.I)
        if p and c:
            out.setdefault(p.group(1).lower(), html.unescape(c.group(1)))
    return out


def parse_instagram_og(og: dict) -> dict:
    """og:description ser ut ungefär så här:
    '1,234 likes, 56 comments - handle on June 1, 2026: "bildtext"'"""
    desc = og.get("og:description") or og.get("description") or ""
    title = og.get("og:title") or ""
    handle, caption = "", ""
    m = re.search(r"-\s*([A-Za-z0-9._]+)\s+on\s+[^:]+:\s*(.*)$", desc, re.S)
    if m:
        handle, caption = m.group(1), m.group(2).strip().strip('"“”').strip()
    if not handle:
        m = re.search(r"\(@([A-Za-z0-9._]+)\)", title)
        if m:
            handle = m.group(1)
    if not caption:
        m = re.search(r'on Instagram:\s*"(.*)"\s*$', title, re.S)
        caption = (m.group(1) if m else "").strip()
    name = ""
    m = re.match(r"\s*([^(@]+?)\s*(?:\(@|on Instagram)", title)
    if m:
        name = m.group(1).strip()
    return {"handle": handle, "caption": caption, "author_name": name,
            "thumbnail_url": og.get("og:image") or ""}


def instagram_shortcode(url: str) -> str | None:
    m = re.search(r"instagram\.com/(?:[A-Za-z0-9._]+/)?(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", url)
    return m.group(1) if m else None


def _strip_tags(s: str) -> str:
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"[ \t]+", " ", html.unescape(s)).strip()


def parse_instagram_embed(page: str) -> dict:
    """Instagrams inbäddningssida (/embed/captioned/) visas utan inloggning och
    innehåller konto, bildtext och en bild."""
    handle, caption, thumb = "", "", ""
    m = re.search(r'class="CaptionUsername"[^>]*>([^<]+)</a>', page)
    if m:
        handle = m.group(1).strip()
    if not handle:
        m = re.search(r'class="UsernameText"[^>]*>([^<]+)<', page)
        handle = m.group(1).strip() if m else ""
    if not handle:
        m = re.search(r'\\?"username\\?"\s*:\s*\\?"([A-Za-z0-9._]+)', page)
        handle = m.group(1) if m else ""
    m = re.search(r'<div class="Caption">(.*?)<div class="CaptionComments"', page, re.S) or \
        re.search(r'<div class="Caption">(.*?)</div>', page, re.S)
    if m:
        body = re.sub(r'<a class="CaptionUsername".*?</a>', "", m.group(1), count=1, flags=re.S)
        caption = _strip_tags(body)
    if not caption:
        m = re.search(r'\\?"edge_media_to_caption\\?".*?\\?"text\\?"\s*:\s*\\?"(.*?)(?<!\\)\\?"', page, re.S)
        if m:
            try:
                caption = json.loads('"' + m.group(1).replace('\\"', '"').replace('"', '\\"') + '"')
            except json.JSONDecodeError:
                caption = m.group(1)
    m = re.search(r'<img[^>]+class="EmbeddedMediaImage"[^>]*>', page)
    if m:
        src = re.search(r'src="([^"]+)"', m.group(0))
        thumb = html.unescape(src.group(1)) if src else ""
        if not caption:
            alt = re.search(r'alt="([^"]*)"', m.group(0))
            caption = html.unescape(alt.group(1)) if alt else ""
    return {"handle": handle, "caption": caption.strip(), "thumbnail_url": thumb}


def _clean_handle(h: str) -> str:
    h = (h or "").strip().lstrip("@")
    return f"@{h}" if h else ""


def fetch_metadata(url: str, client: httpx.Client | None = None) -> dict:
    """Returnerar {platform, url, creator, creator_url, author_name, caption,
    thumbnail_url, found}. Kastar ValueError för länkar som inte stöds."""
    url = url.strip()
    if not re.match(r"^https?://", url):
        url = "https://" + url
    platform = detect_platform(url)
    if not platform:
        raise ValueError("Länken känns inte igen. Klistra in en länk från TikTok, Instagram, YouTube eller Facebook.")
    own = client is None
    client = client or httpx.Client(timeout=TIMEOUT, follow_redirects=True,
                                    headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    meta = {"platform": platform, "url": url, "creator": "", "creator_url": "", "author_name": "",
            "caption": "", "thumbnail_url": "", "found": False, "debug": []}
    try:
        if platform == "tiktok":
            # Korta vm.tiktok.com-länkar: följ omdirigeringen först.
            if "/video/" not in url and "/photo/" not in url:
                try:
                    r = client.get(url)
                    url = str(r.url).split("?")[0]
                    meta["url"] = url
                except httpx.HTTPError:
                    pass
            r = client.get(f"https://www.tiktok.com/oembed?url={quote(url, safe='')}")
            if r.status_code == 200:
                d = r.json()
                h = d.get("author_unique_id") or ""
                if not h:
                    m = re.search(r"tiktok\.com/@([^/?]+)", d.get("author_url") or url)
                    h = m.group(1) if m else ""
                meta.update(creator=_clean_handle(h), author_name=d.get("author_name") or "",
                            caption=d.get("title") or "", thumbnail_url=d.get("thumbnail_url") or "",
                            found=True)
            if not meta["creator"]:
                m = re.search(r"tiktok\.com/@([^/?]+)", url)
                if m:
                    meta["creator"] = _clean_handle(m.group(1))
            if meta["creator"]:
                meta["creator_url"] = f"https://www.tiktok.com/{meta['creator']}"

        elif platform == "youtube":
            vid = youtube_id(url)
            r = client.get(f"https://www.youtube.com/oembed?url={quote(url, safe='')}&format=json")
            if r.status_code == 200:
                d = r.json()
                meta.update(creator=d.get("author_name") or "", creator_url=d.get("author_url") or "",
                            author_name=d.get("author_name") or "", caption=d.get("title") or "",
                            thumbnail_url=d.get("thumbnail_url") or "", found=True)
            if vid and settings.youtube_api_key:
                r = client.get("https://www.googleapis.com/youtube/v3/videos",
                               params={"part": "snippet", "id": vid, "key": settings.youtube_api_key})
                if r.status_code == 200 and r.json().get("items"):
                    sn = r.json()["items"][0]["snippet"]
                    desc = (sn.get("description") or "").strip()
                    title = sn.get("title") or meta["caption"]
                    meta["caption"] = f"{title}\n\n{desc[:1500]}".strip()
                    meta["creator"] = meta["creator"] or sn.get("channelTitle") or ""
                    meta["found"] = True
            if vid and not meta["thumbnail_url"]:
                meta["thumbnail_url"] = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"

        else:  # instagram, facebook
            if platform == "instagram":
                m = re.search(r"instagram\.com/([A-Za-z0-9._]+)/(?:reel|p)/", url)
                if m:
                    meta["creator"] = _clean_handle(m.group(1))
                code = instagram_shortcode(url)
                if code:
                    try:
                        r = client.get(f"https://www.instagram.com/p/{code}/embed/captioned/")
                        meta["debug"].append(f"embed {r.status_code} {len(r.text)}b")
                        if r.status_code == 200:
                            e = parse_instagram_embed(r.text)
                            meta.update(creator=meta["creator"] or _clean_handle(e["handle"]),
                                        caption=e["caption"], thumbnail_url=e["thumbnail_url"])
                            meta["found"] = bool(e["caption"] or e["thumbnail_url"])
                    except httpx.HTTPError:
                        pass
            try:
                if meta["found"]:
                    raise StopIteration
                r = client.get(url)
                meta["debug"].append(f"page {r.status_code} {len(r.text)}b")
                if r.status_code == 200:
                    og = _og(r.text[:400_000])
                    if platform == "instagram":
                        p = parse_instagram_og(og)
                        meta.update(creator=meta["creator"] or _clean_handle(p["handle"]),
                                    author_name=p["author_name"],
                                    caption=meta["caption"] or p["caption"],
                                    thumbnail_url=meta["thumbnail_url"] or p["thumbnail_url"])
                    else:
                        meta.update(caption=(og.get("og:description") or og.get("og:title") or ""),
                                    author_name=og.get("og:title") or "",
                                    thumbnail_url=og.get("og:image") or "")
                    meta["found"] = bool(meta["caption"] or meta["thumbnail_url"])
            except (httpx.HTTPError, StopIteration):
                pass
            if platform == "instagram" and meta["creator"]:
                meta["creator_url"] = f"https://www.instagram.com/{meta['creator'][1:]}/"
    finally:
        if own:
            client.close()
    meta["caption"] = (meta["caption"] or "").strip()[:2500]
    return meta


def fetch_image_b64(url: str, client: httpx.Client | None = None) -> tuple[str, str] | None:
    if not url:
        return None
    own = client is None
    client = client or httpx.Client(timeout=TIMEOUT, follow_redirects=True, headers={"User-Agent": UA})
    try:
        r = client.get(url)
        ctype = (r.headers.get("content-type") or "").split(";")[0].strip()
        if r.status_code != 200 or ctype not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
            return None
        if len(r.content) > 4_000_000:
            return None
        return ctype, base64.b64encode(r.content).decode()
    except httpx.HTTPError:
        return None
    finally:
        if own:
            client.close()


DRAFT_SYSTEM = """You help a video editor at Newsner write a personal outreach message to the private person who posted a video. {desk}

You get what is known about one video: platform, account, display name, caption/description, often a report from a tool that watched the whole video, and usually one frame from it. Sometimes the editor instead attaches a screenshot of the post (with the account name, caption and video frame visible); then read the account handle, caption and what happens from the screenshot. Fill in three short English phrases that slot into this fixed template:

"I recently came across your video of {{request_subject}}, and I just had to reach out. {{request_hook}} ... Would you be open to a short Zoom interview where you tell us a little more about {{request_topic}}?"

- request_subject: a short noun phrase completing "your video of …" (e.g. "rescuing a tiny kitten from a storm drain"). Use "you"/"your" for the creator.
- request_hook: ONE warm, specific sentence about a concrete moment or detail in this video, written as the editor speaking. No clichés, no exaggeration, nothing you cannot see in the caption or frame. For sad or serious stories be gentle and never sensational.
- request_topic: a phrase completing "tell us a little more about …" (e.g. "how she is doing today and what happened after the rescue").
- creator_first_name: the person's first name only if the caption, display name or account clearly gives it, else "".
- summary_sv: one Swedish sentence saying what the video seems to show, so the editor can check you understood it.
- account_handle: the poster's account handle without "@" if a screenshot or the video report shows it, else "".
- confidence: "high" if the caption/frame make the story clear, "low" if you had to guess.

Reply with ONLY a JSON object with exactly these keys."""

DESKS = {
    "animals": "The desk is We Love Animals (WLA): real animal rescue and feel-good animal stories.",
    "human": "The desk is Newsner human interest: genuine, heartwarming or remarkable real-life stories about people.",
}


def draft_fields(meta: dict, feed: str, image: tuple[str, str] | None, client, model: str):
    """Anropar Claude. Returnerar (fält-dict, usage)."""
    facts = (f"Platform: {meta['platform']}\nAccount: {meta.get('creator') or 'unknown'}\n"
             f"Display name: {meta.get('author_name') or 'unknown'}\n"
             f"Caption / description:\n\"\"\"\n{meta.get('caption') or '(none found)'}\n\"\"\"")
    if meta.get("video_analysis"):
        facts += ("\n\nA video-analysis tool watched the whole video and reports (trust this over the caption "
                  "for what happens):\n\"\"\"\n" + meta["video_analysis"][:4000] + "\n\"\"\"")
    if meta.get("editor_note"):
        facts += ("\n\nThe editor watched the video and describes it like this (may be in Swedish; "
                  "trust it over the caption):\n\"\"\"\n" + meta["editor_note"] + "\n\"\"\"")
    content: list = []
    if image:
        content.append({"type": "image", "source": {"type": "base64", "media_type": image[0], "data": image[1]}})
    content.append({"type": "text", "text": facts})
    resp = client.messages.create(
        model=model, max_tokens=600,
        system=DRAFT_SYSTEM.format(desk=DESKS.get(feed, DESKS["animals"])),
        messages=[{"role": "user", "content": content}],
    )
    raw = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
    return parse_draft(raw), resp.usage


def parse_draft(raw: str) -> dict:
    m = re.search(r"\{.*\}", raw, re.S)
    try:
        d = json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        d = {}
    s = lambda k: str(d.get(k) or "").strip()  # noqa: E731
    return {"account_handle": s("account_handle").lstrip("@"),"request_subject": s("request_subject"), "request_hook": s("request_hook"),
            "request_topic": s("request_topic"), "creator_name": s("creator_first_name"),
            "summary": s("summary_sv"), "confidence": s("confidence") or "low"}
