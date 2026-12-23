"""Channel filtering, M3U generation and per-playlist publication checks."""
from __future__ import annotations

import os
import re
import unicodedata
from pathlib import Path
from urllib.parse import urldefrag, quote

from channels import CHANNEL_RULES, TRAD_TO_SIMP, EPG_URL, LOGO_BASE
from probe import parse_url

RULES = [(tuple(row[:3]), re.compile(row[3], re.I)) for row in CHANNEL_RULES]
ORDER = [key for key, _ in RULES]
FILES = {"dual": "my_tv.m3u", "4": "my_tv_ipv4.m3u", "6": "my_tv_ipv6.m3u"}


def match(raw):
    name = unicodedata.normalize("NFKC", raw).translate(TRAD_TO_SIMP)
    name = re.sub(r"\[[^]]*]|\([^)]*\)|【[^】]*】", "", name)
    name = re.sub(r"\s+", "", name.replace("—", "-").replace("_", "-"))
    name = re.sub(r"^央视-?(?=\d)", "CCTV", name)
    name = re.sub(r"^(CCTV-?5)(?:PLUS|＋)", r"\1+", name, flags=re.I)
    name = re.sub(r"^(CCTV-?\d+(?:K|\+)?)-", r"\1", name, flags=re.I)
    name = re.sub(r"(?i)(?:[-|]?(?:1080[PI]?|720P|2160P|FHD|UHD|HD|SD|超高清|超清|高清|标清|蓝光|流畅|测试|备用|备))+$", "", name)
    if not re.match(r"(?i)^CCTV-?[48]K", name):
        name = re.sub(r"(?i)[-]?[48]K$", "", name)
    name = name.strip("-|")
    for key, pattern in RULES:
        if pattern.fullmatch(name):
            return key
    if ("江门" in name and re.fullmatch(r"[\u3400-\u9fff0-9A-Za-z+-]{2,20}", name)
            and not re.search("广告|购物|推广|网址|关注|测试|直播源|下载|公众号", name)):
        return "广东与本地", name, name
    return None


def clean(url):
    url = url.strip().split("$", 1)[0].strip()
    try:
        url = urldefrag(url)[0]
        u = parse_url(url)
    except ValueError:
        return None
    host = u.hostname.lower().rstrip(".")
    if (host == "localhost" or host.endswith((".localhost", ".local", ".invalid"))
            or host == "example.com" or host.endswith(".example.com")
            or u.path.lower().endswith("/ad.m3u8")):
        return None
    return url


def entries(text):
    """A missing URI never hands the next channel's URI to the previous channel."""
    pending = None
    for line in text.lstrip("\ufeff").splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            attrs = re.sub(r'"[^"]*"', '""', line)
            pending = match(attrs.partition(",")[2])
        elif not line or line.startswith("#"):
            continue
        else:
            if pending is not None:
                key, raw = pending, line
            elif "," in line and "#genre#" not in line:
                name, raw = line.split(",", 1)
                key = match(name)
            else:
                continue
            pending = None
            if key:
                url = clean(raw)
                if url:
                    yield key, url


def render(groups, prefer6=False):
    result = {}
    for mode in FILES:
        lines = [f'#EXTM3U x-tvg-url="{EPG_URL}"']
        for key in ORDER + sorted(set(groups) - set(ORDER)):
            buckets = groups.get(key, {})
            grp, name, tvg = key
            families = (("6", "4") if prefer6 else ("4", "6")) if mode == "dual" else (mode,)
            ordered = [u for kind in ("pin", "auto") for fam in families
                       for u in buckets.get(kind + fam, ())]
            logo = LOGO_BASE + quote(tvg, safe="+") + ".png"
            for url in dict.fromkeys(ordered):
                lines.extend([f'#EXTINF:-1 tvg-id="{tvg}" tvg-name="{tvg}" tvg-logo="{logo}" group-title="{grp}",{name}', url])
        result[mode] = "\n".join(lines) + "\n"
    return result


def valid_names(text):
    lines = text.splitlines()
    if not lines or not lines[0].startswith("#EXTM3U") or len(lines) % 2 != 1:
        return set()
    names = set()
    for i in range(1, len(lines), 2):
        if not lines[i].startswith("#EXTINF:") or not clean(lines[i+1]):
            return set()
        names.add(lines[i].rsplit(",", 1)[-1])
    return names


def atomic(path: Path, text: str):
    if path.exists() and path.read_bytes() == text.encode("utf8"):
        return
    path.parent.mkdir(exist_ok=True, parents=True)
    part = path.with_suffix(path.suffix + ".part")
    with part.open("w", encoding="utf-8", newline="\n") as output:
        output.write(text)
        output.flush()
        os.fsync(output.fileno())
    os.replace(part, path)


def publish(folder, playlists, minimum=0.7):
    status = {}
    for mode, filename in FILES.items():
        path = folder / filename
        old = valid_names(path.read_text(encoding="utf-8-sig")) if path.is_file() else set()
        new = valid_names(playlists[mode])
        if not new or (old and len(old & new) < minimum * len(old)):
            status[mode] = "kept" if old else "absent"
        else:
            atomic(path, playlists[mode])
            status[mode] = "updated"
    return status
