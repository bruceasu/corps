"""Web readers for native Corps tools and the embedded secretary."""

import html
from html.parser import HTMLParser
import http.client
import ipaddress
import re
import socket
import ssl
import urllib.parse
import urllib.request


class PublicPageStatus(ValueError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"网页返回 {status}，请换一个公开来源。")


def response_text(response, charset, *, max_bytes=None):
    raw = response.read() if max_bytes is None else response.read(max_bytes + 1)
    if max_bytes is not None and len(raw) > max_bytes:
        raise ValueError("网页内容过大，请选择更具体的页面。")
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        if max_bytes is None:
            raise
        return raw.decode("utf-8", errors="replace")


def fetch_native_page(url):
    request = urllib.request.Request(url, headers={"User-Agent": "corps/1.0"}, method="GET")
    with urllib.request.urlopen(request, timeout=20) as response:
        return response_text(response, response.headers.get_content_charset() or "utf-8")


def duckduckgo_results(body, limit):
    pattern = re.compile(
        r"""<a\b(?=[^>]*\bclass=["'][^"']*\b(?:result__a|result-link)\b[^"']*["'])[^>]*\bhref=["']([^"']+)["'][^>]*>(.*?)</a>""",
        re.IGNORECASE | re.DOTALL)
    for index, match in enumerate(pattern.finditer(body), start=1):
        if index > limit:
            break
        title = re.sub(r"<[^>]+>", " ", html.unescape(match[2]))
        yield " ".join(title.split()), html.unescape(match[1])


def search_public(query, engine="duckduckgo"):
    if not isinstance(query, str) or not query.strip() or len(query) > 1000:
        raise ValueError("搜索内容为空或过长。")
    if engine == "yahoo":
        return fetch_page("https://search.yahoo.co.jp/search?" + urllib.parse.urlencode({"p": query}))
    if engine != "duckduckgo":
        raise ValueError("未知的公开搜索来源。")
    try:
        url, body = fetch_public_document("https://lite.duckduckgo.com/lite/?" + urllib.parse.urlencode({"q": query}))
    except PublicPageStatus as error:
        if error.status in {202, 403, 429}:
            raise ValueError(f"DuckDuckGo 未提供可读取的搜索结果（HTTP {error.status}）。可明确选择其他搜索来源。") from None
        raise
    results, links = [], []
    for title, href in duckduckgo_results(body, 20):
        href = urllib.parse.urljoin(url, href)
        try:
            parsed = urllib.parse.urlsplit(href)
            if parsed.hostname in {"duckduckgo.com", "html.duckduckgo.com", "lite.duckduckgo.com"} and parsed.path == "/l/":
                href = urllib.parse.parse_qs(parsed.query).get("uddg", [href])[0]
                parsed = urllib.parse.urlsplit(href)
        except ValueError:
            continue
        if parsed.scheme == "https" and parsed.hostname and not (parsed.username or parsed.password):
            links.append(href)
            results.append(f"{title} | {href}")
    return {"url": url, "text": "\n".join(results)[:14000] or "未从 DuckDuckGo 网页取得可读的搜索结果。", "links": links}


class TextPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.parts, self.links = [], []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}: self.hidden += 1
        if tag == "a" and len(self.links) < 30:
            href = dict(attrs).get("href", "")
            if href.startswith("https://"): self.links.append(href)

    def handle_endtag(self, tag):
        if tag in {"script", "style"}: self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden and data.strip(): self.parts.append(data.strip())


def fetch_page(url):
    url, text = fetch_public_document(url)
    parser = TextPage()
    parser.feed(text)
    return {"url": url, "text": "\n".join(parser.parts)[:14000], "links": parser.links}


def fetch_public_document(url):
    if not isinstance(url, str):
        raise ValueError("网页地址格式无效。")
    for _ in range(4):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment or len(url) > 4096 or parsed.port not in {None, 443}:
            raise ValueError("网页读取仅支持无登录信息的公开 HTTPS 地址。")
        addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
            raise ValueError("日常网页工具不访问本机或内网地址；如有需要，请单独说明授权范围。")
        # Connect to a checked address, retaining the original TLS identity.
        connection = http.client.HTTPSConnection(parsed.hostname, timeout=20)
        try:
            connection.sock = ssl.create_default_context().wrap_socket(
                socket.create_connection((addresses[0][4][0], 443), timeout=20), server_hostname=parsed.hostname)
            path = urllib.parse.urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
            connection.request("GET", path, headers={"User-Agent": "AIW-Personal-Assistant/1.0", "Accept-Encoding": "identity"})
            response = connection.getresponse()
            if response.status in {301, 302, 303, 307, 308}:
                url = urllib.parse.urljoin(url, response.getheader("Location", ""))
                continue
            if response.status != 200:
                raise PublicPageStatus(response.status)
            mime = response.getheader("Content-Type", "").lower()
            if not any(kind in mime for kind in ("text/", "application/json", "application/xhtml")):
                raise ValueError("该网页不是可读取的文本内容。")
            charset = re.search(r"charset=([\w-]+)", mime)
            return url, response_text(response, charset.group(1) if charset else "utf-8", max_bytes=512_000)
        finally:
            connection.close()
    raise ValueError("网页重定向次数过多，已停止读取。")


