"""MCP-сервер для веба: поиск (DuckDuckGo, без ключа) и чтение страниц как текста.

Страница отдаётся очищенным текстом без разметки, скриптов и навигации, кусками по
max_chars: модели не нужно читать весь HTML, чтобы найти ответ.
Адреса локальной сети и localhost закрыты (защита от SSRF), если не задан WEB_ALLOW_PRIVATE=1.
Имя хоста резолвится один раз, проверяется, и соединение идёт именно на проверенный IP (с Host и SNI
исходного имени) — иначе DNS rebinding подменил бы адрес между проверкой и запросом. Редиректы
обрабатываются вручную, каждый шаг проверяется так же.

Запуск: python servers/web_server.py
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import urllib.request
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urljoin, urlparse, urlunparse

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
USER_AGENT = "Mozilla/5.0 (compatible; PolyMCP/1.0)"
SEARCH_URL = "https://html.duckduckgo.com/html/"
TIMEOUT = float(os.environ.get("WEB_TIMEOUT", "20"))
MAX_DOWNLOAD = 3_000_000
RAW_SKIP_TAGS = {"script", "style", "noscript", "svg", "iframe", "template"}  # не текст вообще
LAYOUT_SKIP_TAGS = {"nav", "footer", "header", "aside", "form"}  # обвязка страницы; часто не закрыты
SKIP_TAGS = RAW_SKIP_TAGS | LAYOUT_SKIP_TAGS
MAX_REDIRECTS = 5
BLOCK_TAGS = {"p", "div", "br", "li", "tr", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6", "pre",
              "blockquote", "table", "ul", "ol", "dt", "dd"}

mcp = FastMCP("web", log_level="WARNING")


class _TextExtractor(HTMLParser):
    def __init__(self, skip_tags: set[str] = SKIP_TAGS) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self.skip_tags = skip_tags
        self._open: dict[str, int] = {}  # счётчик по каждому тегу: </footer> не закрывает <header>
        self._in_title = False

    @property
    def _skip(self) -> bool:
        return any(self._open.values())

    def handle_starttag(self, tag, attrs):
        if tag in self.skip_tags:
            self._open[tag] = self._open.get(tag, 0) + 1
        elif tag == "title":
            self._in_title = True
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")
            if tag in ("h1", "h2", "h3"):
                self.parts.append("## ")
            elif tag == "li":
                self.parts.append("- ")

    def handle_endtag(self, tag):
        if tag in self.skip_tags and self._open.get(tag):
            self._open[tag] -= 1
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
    """Текст страницы без скриптов и обвязки (меню, шапка, подвал).

    Если какой-то тег обвязки не закрыт, строгий разбор отрезал бы всю страницу после него.
    Поэтому, когда без обвязки остаётся заметно меньше трети текста, берём разбор, который
    выбрасывает только скрипты и стили."""
    strict = _TextExtractor()
    strict.feed(html)
    title, text = strict.title.strip(), strict.text()
    lenient = _TextExtractor(RAW_SKIP_TAGS)
    lenient.feed(html)
    full = lenient.text()
    if len(full) > 400 and len(text) < 0.3 * len(full):
        return title, full
    return title, text


def _public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip.is_global and not (ip.is_multicast or ip.is_loopback or ip.is_link_local or ip.is_reserved)


def _resolve_public(url: str) -> tuple[str, str | None]:
    """Проверяет адрес и возвращает (url, IP для соединения). IP None — проверка выключена."""
    parsed = urlparse(url if "://" in url else f"https://{url}")
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Only http(s) URLs are supported: {url!r}")
    if os.environ.get("WEB_ALLOW_PRIVATE") == "1":
        return parsed.geturl(), None
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80),
                                   proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise ValueError(f"Cannot resolve {parsed.hostname}: {exc}") from exc
    ips = [ipaddress.ip_address(info[4][0]) for info in infos]
    if not ips or not all(_public(ip) for ip in ips):
        raise PermissionError(f"{parsed.hostname} resolves to a private address; blocked")
    return parsed.geturl(), str(ips[0])


def _check_url(url: str) -> str:
    return _resolve_public(url)[0]


def _via_proxy(url: str) -> bool:
    """Идёт ли запрос через HTTP(S)-прокси из окружения: тогда адрес резолвит прокси, а не мы."""
    parsed = urlparse(url)
    proxies = urllib.request.getproxies()
    return bool(proxies.get(parsed.scheme) or proxies.get("all")) and not urllib.request.proxy_bypass(
        parsed.hostname or "")


def _pinned(url: str, ip: str | None) -> tuple[str, dict[str, str], dict[str, str]]:
    """URL с проверенным IP вместо имени, плюс Host и SNI исходного имени (сертификат проверяется по имени).

    Через прокси соединение идёт к прокси, а не на этот IP, и прокси пускает по имени хоста —
    тогда имя оставляем; локальная проверка адреса всё равно выполнена."""
    if ip is None or _via_proxy(url):
        return url, {}, {}
    parsed = urlparse(url)
    host = f"[{ip}]" if ":" in ip else ip
    netloc = f"{host}:{parsed.port}" if parsed.port else host
    host_header = parsed.hostname + (f":{parsed.port}" if parsed.port else "")
    extensions = {"sni_hostname": parsed.hostname} if parsed.scheme == "https" else {}
    return urlunparse(parsed._replace(netloc=netloc)), {"Host": host_header}, extensions


def _client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT, follow_redirects=False, headers={"User-Agent": USER_AGENT})


@mcp.tool(annotations=READ_ONLY)
def web_search(query: str, max_results: int = 8) -> str:
    """Search the web (DuckDuckGo). Returns numbered results: title, URL and snippet."""
    with _client() as client:
        response = client.post(SEARCH_URL, data={"q": query})
    html = response.text
    if response.status_code != 200 or "anomaly-modal" in html or "bots use DuckDuckGo" in html:
        # 202 и страница с капчей — DuckDuckGo временно ограничил запросы, а не «ничего не нашлось»
        raise RuntimeError(f"DuckDuckGo search is temporarily unavailable (HTTP {response.status_code}, "
                           "likely rate-limited or a captcha); try again later or fetch a known URL directly")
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
    target = url
    with _client() as client:
        for _ in range(MAX_REDIRECTS + 1):
            target, ip = _resolve_public(target)
            pinned, headers, extensions = _pinned(target, ip)
            request = client.build_request("GET", pinned, headers=headers, extensions=extensions)
            response = client.send(request, stream=True)
            try:
                if response.is_redirect and response.headers.get("location"):
                    target = urljoin(target, response.headers["location"])  # следующий шаг проверим заново
                    continue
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
                break
            finally:
                response.close()
        else:
            raise RuntimeError(f"Too many redirects (>{MAX_REDIRECTS}) for {url}")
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
