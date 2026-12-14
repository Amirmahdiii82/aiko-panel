"""Iranian web fetcher & content extractor for n8n competitor research (direct Iran IP)."""
import asyncio
import ipaddress
import logging
import re
import socket
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from ...core import config as core_config

log = logging.getLogger("aiko.content.crawler")
MAX_URLS = 8
MAX_HTML_BYTES = 1_200_000
MAX_TEXT_CHARS = 6_000


def _is_safe_url(url: str) -> tuple[bool, str]:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False, "invalid_url"
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False, "unsupported_scheme"
    host = parsed.hostname.lower()
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local") or host.endswith(".internal"):
        return False, "blocked_host"
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False, "dns_failed"
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
            return False, "blocked_private_ip"
    return True, ""


def extract_article_structure(html: str, url: str) -> dict:
    """Extract clean title, meta description, H1-H3 outline, and readable body text."""
    soup = BeautifulSoup(html, "lxml")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    meta_desc = ""
    meta = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    if meta and meta.get("content"):
        meta_desc = str(meta["content"]).strip()

    for tag in soup(["script", "style", "noscript", "svg", "iframe", "header", "footer", "nav", "aside", "form"]):
        tag.decompose()

    root = soup.find("article") or soup.find("main") or soup.body or soup
    headings = []
    for level in ("h1", "h2", "h3"):
        for h in root.find_all(level):
            txt = re.sub(r"\s+", " ", h.get_text(" ", strip=True))
            if txt and len(headings) < 40:
                headings.append({"level": level, "text": txt[:200]})

    raw_text = re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", root.get_text("\n", strip=True)))
    return {
        "url": url,
        "title": title[:240],
        "meta_description": meta_desc[:320],
        "headings": headings,
        "text": raw_text[:MAX_TEXT_CHARS],
        "char_count": len(raw_text),
    }


async def fetch_one(client: httpx.AsyncClient, url: str) -> dict:
    ok, reason = await asyncio.to_thread(_is_safe_url, url)
    if not ok:
        return {"url": url, "ok": False, "error": reason}
    try:
        r = await client.get(url)
    except httpx.HTTPError as exc:
        return {"url": url, "ok": False, "error": exc.__class__.__name__}
    if r.status_code >= 400:
        return {"url": url, "ok": False, "status": r.status_code, "error": f"HTTP {r.status_code}"}
    ctype = (r.headers.get("content-type") or "").lower()
    if "html" not in ctype and "text" not in ctype:
        return {"url": url, "ok": False, "status": r.status_code, "error": f"non_html:{ctype[:40]}"}
    body = r.content[:MAX_HTML_BYTES].decode(r.encoding or "utf-8", errors="replace")
    extracted = await asyncio.to_thread(extract_article_structure, body, str(r.url))
    return {"ok": True, "status": r.status_code, **extracted}


async def fetch_iran_urls(urls: list[str]) -> list[dict]:
    """Fetch up to MAX_URLS Iranian web pages directly (never via outbound proxy)."""
    clean = [str(u).strip() for u in urls if str(u).strip()][:MAX_URLS]
    if not clean:
        return []
    headers = {
        "User-Agent": core_config.BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.5",
    }
    iran_proxy = (core_config.env("IRAN_PROXY_URL") or core_config.env("HTTP_PROXY_URL") or "").strip() or None
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(18, connect=10),
        follow_redirects=True,
        max_redirects=4,
        trust_env=False,
        proxy=iran_proxy,
        headers=headers,
    ) as client:
        return list(await asyncio.gather(*(fetch_one(client, u) for u in clean)))
