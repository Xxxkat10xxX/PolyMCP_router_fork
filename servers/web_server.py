"""MCP-сервер для веба: поиск (DuckDuckGo, без ключа) и чтение страниц как текста.

Страница отдаётся очищенным текстом без разметки, скриптов и навигации, кусками по
max_chars: модели не нужно читать весь HTML, чтобы найти ответ.
Адреса локальной сети и localhost закрыты (защита от SSRF), если не задан WEB_ALLOW_PRIVATE=1.

Запуск: python servers/web_server.py
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
USER_AGENT = "Mozilla/5.0 (compatible; PolyMCP/1.0)"
SEARCH_URL = "https://html.duckduckgo.com/html/"
TIMEOUT = float(os.environ.get("WEB_TIMEOUT", "20"))
MAX_DOWNLOAD = 3_000_000
SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "header", "aside", "form", "iframe", "template"}
BLOCK_TAGS = {"p", "div", "br", "li", "tr", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6", "pre",
              "blockquote", "table", "ul", "ol", "dt", "dd"}

mcp = FastMCP("web", log_level="WARNING")


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in SKIP_TAGS:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")
            if tag in ("h1", "h2", "h3"):
                self.parts.append("## ")
            elif tag == "li":
                self.parts.append("- ")

    def handle_endtag(self, tag):
        if tag in SKIP_TAGS and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(data)

    def text(self) -> str:
        raw = "".join(self.parts)
        lines = [re.sub(r"[ \t\xa0]+", " ", line).strip() for line in raw.splitlines()]
        out: list[str] = []
        for line in lines:
            if line in ("-", "##", "## -"):  # пустые пункты меню и заголовки-иконки
                line = ""
            if line or (out and out[-1]):
                out.append(line)
        return "\n".join(out).strip()


def html_to_text(html: str) -> tuple[str, str]:
    parser = _TextExtractor()
    parser.feed(html)
    return parser.title.strip(), parser.text()


def _check_url(url: str) -> str:
    parsed = urlparse(url if "://" in url else f"https://{url}")
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Only http(s) URLs are supported: {url!r}")
    if os.environ.get("WEB_ALLOW_PRIVATE") != "1":
        try:
            infos = socket.getaddrinfo(parsed.hostname, None)
        except socket.gaierror as exc:
            raise ValueError(f"Cannot resolve {parsed.hostname}: {exc}") from exc
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if not ip.is_global or ip.is_multicast or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                raise PermissionError(f"{parsed.hostname} resolves to a private address; blocked")
    return parsed.geturl()


def _client(check_redirects: bool = False) -> httpx.Client:
    hooks = {"request": [lambda request: _check_url(str(request.url))]} if check_redirects else {}
    return httpx.Client(timeout=TIMEOUT, follow_redirects=True, headers={"User-Agent": USER_AGENT},
                        event_hooks=hooks)


@mcp.tool(annotations=READ_ONLY)
def web_search(query: str, max_results: int = 8) -> str:
    """Search the web (DuckDuckGo). Returns numbered results: title, URL and snippet."""
    with _client() as client:
        response = client.post(SEARCH_URL, data={"q": query})
        response.raise_for_status()
    html = response.text
    results = []
    for block in re.split(r'<div class="result results_links', html)[1:]:
        link = re.search(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, flags=re.S)
        if not link:
            continue
        href = link.group(1)
        if "uddg=" in href:
            href = unquote(parse_qs(urlparse(href).query).get("uddg", [href])[0])
        if "duckduckgo.com/y.js" in href:  # реклама
            continue
        snippet = re.search(r'class="result__snippet"[^>]*>(.*?)</a>', block, flags=re.S)
        title = html_to_text(link.group(2))[1].replace("\n", " ")
        text = html_to_text(snippet.group(1))[1].replace("\n", " ") if snippet else ""
        results.append(f"{len(results) + 1}. {title}\n   {href}\n   {text}")
        if len(results) >= max(1, min(max_results, 15)):
            break
    return "\n".join(results) or f"No results for {query!r}"


@mcp.tool(annotations=READ_ONLY)
def fetch_page(url: str, start: int = 0, max_chars: int = 6000) -> str:
    """Fetch a web page as clean text. Long pages come in chunks: continue with start=<next offset>."""
    target = _check_url(url)
    with _client(check_redirects=True) as client:  # каждый редирект проверяется заново
        with client.stream("GET", target) as response:
            response.raise_for_status()
            chunks, size = [], 0
            for chunk in response.iter_bytes():
                chunks.append(chunk)
                size += len(chunk)
                if size > MAX_DOWNLOAD:
                    break
            body = b"".join(chunks)
            ctype = response.headers.get("content-type", "")
            encoding = response.encoding or "utf-8"
    raw = body.decode(encoding, errors="replace")
    if "html" in ctype or raw.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
        title, text = html_to_text(raw)
    elif ctype.startswith("text/") or "json" in ctype or "xml" in ctype:
        title, text = "", raw
    else:
        return f"{target}: unsupported content type {ctype!r} ({len(body)} bytes)"
    max_chars = max(500, min(max_chars, 20_000))
    start = max(0, start)
    piece = text[start:start + max_chars]
    end = start + len(piece)
    more = f"\n... (chars {start}-{end} of {len(text)}; continue with start={end})" if end < len(text) else ""
    head = f"{title}\n{target}\n\n" if title else f"{target}\n\n"
    return head + piece + more


if __name__ == "__main__":
    mcp.run()
