"""Bounded HTTP requests and short media samples. No third-party packages."""
from __future__ import annotations

import http.client
import ipaddress
import json
import re
import urllib.request
import socket
import ssl
import threading
import time
from functools import lru_cache
from urllib.parse import urljoin, urlsplit, urldefrag, quote

LIMIT = 12 * 1024 * 1024
SAMPLE = 96 * 1024
CONTEXT = ssl.create_default_context()
ERRORS = (OSError, ValueError, http.client.HTTPException, EOFError)


def parse_url(url):
    if not url or len(url) > 4096 or any(c.isspace() or ord(c) < 32 for c in url):
        raise ValueError("invalid URL")
    u = urlsplit(url)
    if (u.scheme not in ("http", "https") or not u.hostname or u.username is not None
            or "\\" in url or "%" in u.hostname or u.port == 0 or '"' in url):
        raise ValueError("unsupported URL")
    return u


def public(ip):
    if ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo):
        return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_loopback)


_VIRTUAL = ipaddress.ip_network("198.18.0.0/15")
_DNS_GATE = threading.BoundedSemaphore(5)


@lru_cache(maxsize=2048)
def system_ips(host):
    try:
        return (ipaddress.ip_address(host),)
    except ValueError:
        try:
            rows = socket.getaddrinfo(host, 80, type=socket.SOCK_STREAM)
            return tuple(dict.fromkeys(ipaddress.ip_address(row[4][0]) for row in rows))
        except (OSError, UnicodeError, ValueError):
            return ()


def resolve(host):
    return tuple(str(ip) for ip in system_ips(host) if public(ip))


def virtual_domain(host):
    # Only a DNS answer can be virtual. Never accept a literal special address.
    if not re.fullmatch(r"(?i)(?:[a-z0-9-]{1,63}\.)+[a-z]{2,63}", host) or len(host) > 253:
        return False
    if host.endswith((".lan", ".local", ".localhost", ".internal", ".home", ".test", ".invalid")):
        return False
    ips = system_ips(host)
    return bool(ips) and all(ip in _VIRTUAL for ip in ips)


def resolve_source(host):
    # Only for the HTTPS upstream domains named in channels.py, never media.
    from channels import UPSTREAM_SOURCES
    trusted = {urlsplit(u).hostname for u in UPSTREAM_SOURCES if u.startswith("https://")}
    if host in trusted and virtual_domain(host):
        return tuple(str(ip) for ip in system_ips(host))
    return resolve(host)


def lookup_record(host, record):
    for endpoint in ("https://dns.google/resolve", "https://cloudflare-dns.com/dns-query"):
        try:
            with _DNS_GATE:
                req = urllib.request.Request(f"{endpoint}?name={host}&type={record}",
                                             headers={"Accept": "application/dns-json"})
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
                with opener.open(req, timeout=4) as response:
                    payload = json.loads(response.read(32768))
            code, version = (1, 4) if record == "A" else (28, 6)
            results = []
            for row in payload.get("Answer", []):
                if row.get("type") == code:
                    ip = ipaddress.ip_address(row["data"])
                    if ip.version == version and public(ip):
                        results.append(str(ip))
            return tuple(dict.fromkeys(results))
        except ERRORS + (KeyError, TypeError, AttributeError):
            continue
    return ()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


@lru_cache(maxsize=2048)
def resolve_public(host):
    """Recover A/AAAA for public feeds on networks returning synthetic DNS."""
    if not virtual_domain(host):
        return resolve(host)
    return lookup_record(host, "A") + lookup_record(host, "AAAA")


class Client:
    """Connect to the selected public address, keeping SNI and Host unchanged."""

    def __init__(self, timeout=5, resolver=resolve):
        self.timeout = timeout
        self.resolver = resolver
        self.locks = {}
        self.guard = threading.Lock()

    def families(self, url):
        host = parse_url(url).hostname
        return {ipaddress.ip_address(ip).version for ip in self.resolver(host)}

    def request(self, u, ip, limit, end, strict):
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        port = u.port or (443 if u.scheme == "https" else 80)
        conn = http.client.HTTPConnection(u.hostname, port, timeout=remaining)
        try:
            sock = socket.create_connection((ip, port), timeout=remaining)
            conn.sock = sock
            if u.scheme == "https":
                conn.sock = CONTEXT.wrap_socket(sock, server_hostname=u.hostname)
            transport = conn.sock
            target = quote(u.path or "/", safe="/%:@!$&'()*+,;=-._~")
            if u.query:
                target += "?" + quote(u.query, safe="/%:@!$&'()*+,;=?-._~")
            headers = {"User-Agent": "Mozilla/5.0 YourTV/1.0", "Connection": "close",
                       "Accept-Encoding": "identity", "Host": u.netloc.encode("idna").decode("ascii")}
            conn.request("GET", target, headers=headers)
            with conn.getresponse() as res:
                if res.status in (301, 302, 303, 307, 308):
                    return b"", res.getheader("Location") or ""
                if res.status not in (200, 206):
                    raise ValueError(f"HTTP {res.status}")
                out = bytearray()
                while not res.isclosed() and len(out) < limit + int(strict):
                    left = end - time.monotonic()
                    if left <= 0:
                        raise TimeoutError
                    transport.settimeout(left)
                    piece = res.read1(min(65536, limit + int(strict) - len(out)))
                    if not piece:
                        break
                    out.extend(piece)
                    if not strict and len(out) >= 16384 and media(out):
                        break
                if not out or len(out) > limit or (strict and res.length):
                    raise ValueError("empty, truncated or oversized response")
                return bytes(out), None
        finally:
            conn.close()

    def get(self, url, family=None, limit=SAMPLE, strict=False):
        for _ in range(5):
            u = parse_url(url)
            resolver = resolve_source if strict and self.resolver is resolve and u.scheme == "https" else self.resolver
            ips = [ip for ip in resolver(u.hostname)
                   if family is None or ipaddress.ip_address(ip).version == family]
            if not ips:
                raise ValueError("no public address of required family")
            with self.guard:
                gate = self.locks.setdefault(u.hostname, threading.BoundedSemaphore(2))
            for ip in ips[:2]:
                try:
                    with gate:
                        end = time.monotonic() + self.timeout
                        data, dest = self.request(u, ip, limit, end, strict)
                    break
                except ERRORS as exc:
                    last = exc
            else:
                raise last
            if dest is None:
                return data, url
            if not dest:
                raise ValueError("missing redirect")
            url = urldefrag(urljoin(url, dest))[0]
            if u.scheme == "https" and urlsplit(url).scheme != "https":
                raise ValueError("TLS downgrade")
        raise ValueError("too many redirects")


def media(data):
    """Recognize TS sync bytes, fMP4 boxes and FLV headers, never just HTTP 200."""
    if len(data) < 564 or data[:64].lstrip().startswith((b"<", b"{", b"#EXTM3U")):
        return False
    if data[:4] == b"FLV\x01" or data[4:8] in (b"ftyp", b"styp", b"moof", b"sidx"):
        return True
    return any(data[i] == data[i+188] == data[i+376] == 0x47 and data[i+3] & 0x30
               for i in range(188))


def sample(client, url, family):
    start = time.monotonic()
    for depth in range(4):
        body, final = client.get(url, family)
        if media(body):
            elapsed = max(time.monotonic() - start, 0.001)
            return round(elapsed * 1000), round(len(body) / 1024 / elapsed, 2)
        text = body.decode("utf-8-sig", "replace").strip()
        lines = [s.strip() for s in text.splitlines() if s.strip()]
        if not lines or lines[0] != "#EXTM3U" or depth == 3:
            raise ValueError("not media")
        if any(s.startswith("#EXT-X-KEY:") and "METHOD=NONE" not in s for s in lines):
            raise ValueError("encrypted stream not verified")
        variants, segments = [], []
        kind = None
        for line in lines:
            if line.startswith("#EXT-X-STREAM-INF:"):
                kind = variants
            elif line.startswith("#EXTINF:"):
                kind = segments
            elif not line.startswith("#") and kind is not None:
                kind.append(line)
                kind = None
        if segments:
            ref = segments[-2] if len(segments) > 1 else segments[-1]
        elif variants:
            ref = variants[0]
        else:
            raise ValueError("no segments")
        url = urljoin(final, ref)
    raise ValueError("HLS depth")
