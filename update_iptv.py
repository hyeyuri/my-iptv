import os
import re
import ssl
import time
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta

# ================= 个人偏好开关 =================
# False = IPv4 线路排前、IPv6 紧随其后（兼容未开 IPv6 的环境）
# 如果确认家里已通 IPv6，可改为 True（IPv6 央视 1-13 通常更全更稳）
PREFER_IPV6 = False

# 每个频道最终保留的线路上限
MAX_IPV4_PER_CHANNEL = 8
MAX_IPV6_PER_CHANNEL = 4

# 并发测速参数
ENABLE_PROBE = True
PROBE_TIMEOUT = 3.5
PROBE_WORKERS = 24
MAX_CANDIDATES_TO_PROBE = 20

# EPG 节目单与台标库
EPG_URL = "https://live.fanmingming.cn/e.xml"
LOGO_BASE = "https://live.fanmingming.cn/tv/"

# 上游活跃开源直播源：(是否为上游已验效可信源, URL)
# 注：含中文文件名已做 URL 编码，防止 Python urllib 请求报错
UPSTREAM_SOURCES = [
    (True,  "https://raw.githubusercontent.com/jiandantv/IPTV2026/main/live.m3u"),
    (True,  "https://raw.githubusercontent.com/jiandantv/IPTV2026/main/live_lite.m3u"),
    (True,  "https://raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv4.m3u"),
    (True,  "https://raw.githubusercontent.com/suxuang/myIPTV/main/%E7%A7%BB%E5%8A%A8IPTV.m3u"),
    (True,  "https://raw.githubusercontent.com/suxuang/myIPTV/main/%E6%A6%B4%E8%8A%92%E7%94%B5%E8%A7%86.txt"),
    (False, "https://raw.githubusercontent.com/kimwang1978/collect-tv-txt/main/merged_output.m3u"),
    (False, "https://raw.githubusercontent.com/YanG-1989/m3u/main/Gather.m3u"),
    # IPv6 上游（用于双栈 my_tv.m3u 和纯 IPv6 版 my_tv_ipv6.m3u）
    (True,  "https://raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv6.m3u"),
    (True,  "https://raw.githubusercontent.com/suxuang/myIPTV/main/ipv6.m3u"),
]

# 黑名单关键字（过滤内网、失效占位、网页套壳与广告源）
URL_BLACKLIST = [
    "127.0.0.1", "localhost", "192.168.", "10.0.",
    "example.com", "ad.m3u8", "epg.pw/test", "webview://"
]

# 繁体转简体常用字映射
TRAD_TO_SIMP = str.maketrans({
    "臺": "台", "鳳": "凤", "凰": "凰", "資": "资", "訊": "讯",
    "東": "东", "衛": "卫", "視": "视", "灣": "湾", "區": "区",
    "廣": "广", "門": "门", "綜": "综", "合": "合", "新": "新",
    "聞": "闻", "無": "无", "線": "线", "綫": "线", "財": "财",
    "經": "经", "體": "体", "育": "育", "紀": "纪", "錄": "录",
    "戲": "戏", "電": "电", "影": "影", "劇": "剧", "國": "国",
    "際": "际", "軍": "军", "鄉": "乡", "僑": "侨", "藝": "艺",
})

# ================= 精简专属频道清单 =================
# 格式：(分组名, 规范显示名, EPG/台标ID, 匹配正则)
CHANNEL_RULES = [
    # 1. 央视频道（仅保留 CCTV-1 至 CCTV-13 + CCTV-5+）
    ("央视频道", "CCTV-1 综合",      "CCTV1",  r"^(CCTV-?1(?!\d)(综合)?|(央视|中央)[一1]套)$"),
    ("央视频道", "CCTV-2 财经",      "CCTV2",  r"^(CCTV-?2(?!\d)(财经)?|(央视|中央)[二2]套)$"),
    ("央视频道", "CCTV-3 综艺",      "CCTV3",  r"^(CCTV-?3(?!\d)(综艺)?|(央视|中央)[三3]套)$"),
    ("央视频道", "CCTV-4 中文国际",  "CCTV4",  r"^(CCTV-?4(?!K|\d)(中文国际|亚洲|欧洲|美洲)?|(央视|中央)[四4]套)$"),
    ("央视频道", "CCTV-5 体育",      "CCTV5",  r"^(CCTV-?5(?!\+|\d)(体育)?|(央视|中央)[五5]套)$"),
    ("央视频道", "CCTV-5+ 体育赛事", "CCTV5+", r"^(CCTV-?5(\+|PLUS)(体育赛事)?)$"),
    ("央视频道", "CCTV-6 电影",      "CCTV6",  r"^(CCTV-?6(?!\d)(电影)?|(央视|中央)[六6]套)$"),
    ("央视频道", "CCTV-7 国防军事",  "CCTV7",  r"^(CCTV-?7(?!\d)(国防军事|军事|军事农业)?|(央视|中央)[七7]套)$"),
    ("央视频道", "CCTV-8 电视剧",    "CCTV8",  r"^(CCTV-?8(?!K|\d)(电视剧)?|(央视|中央)[八8]套)$"),
    ("央视频道", "CCTV-9 纪录",      "CCTV9",  r"^(CCTV-?9(?!\d)(纪录|记录)?|(央视|中央)[九9]套)$"),
    ("央视频道", "CCTV-10 科教",     "CCTV10", r"^(CCTV-?10(科教)?|(央视|中央)(十|10)套)$"),
    ("央视频道", "CCTV-11 戏曲",     "CCTV11", r"^(CCTV-?11(戏曲)?|(央视|中央)(十一|11)套)$"),
    ("央视频道", "CCTV-12 社会与法", "CCTV12", r"^(CCTV-?12(社会与法)?|(央视|中央)(十二|12)套)$"),
    ("央视频道", "CCTV-13 新闻",     "CCTV13", r"^(CCTV-?13(新闻)?|(央视|中央)(十三|13)套)$"),

    # 2. 广东与本地（仅保留珠江、大湾区、深圳、广东卫视、江门）
    ("广东与本地", "广东卫视",     "广东卫视",     r"^广东卫视$"),
    ("广东与本地", "广东珠江",     "广东珠江",     r"^(广东)?珠江(台|频道|经济)?$"),
    ("广东与本地", "大湾区卫视",   "大湾区卫视",   r"^(广东)?大湾区(卫视)?$"),
    ("广东与本地", "深圳卫视",     "深圳卫视",     r"^深圳卫视$"),
    ("广东与本地", "江门综合",     "江门综合",     r"^江门(新闻)?(综合|一套|1套|台)$"),
    ("广东与本地", "江门侨乡生活", "江门侨乡生活", r"^江门(侨乡生活|公共|教育|二套|2套)$"),

    # 3. 精选卫视与港澳（仅保留东方、凤凰、翡翠、明珠）
    ("精选卫视与港澳", "东方卫视", "东方卫视", r"^东方卫视$"),
    ("精选卫视与港澳", "凤凰中文", "凤凰中文", r"^凤凰(卫视)?中文(台)?$"),
    ("精选卫视与港澳", "凤凰资讯", "凤凰资讯", r"^凤凰(卫视)?资讯(台)?$"),
    ("精选卫视与港澳", "凤凰香港", "凤凰香港", r"^凤凰(卫视)?香港(台)?$"),
    ("精选卫视与港澳", "翡翠台",   "翡翠台",   r"^(香港|TVB|无线)?翡翠(台)?$"),
    ("精选卫视与港澳", "明珠台",   "明珠台",   r"^(香港|TVB|无线)?明珠(台)?$"),
]

COMPILED_RULES = [
    (grp, cname, tvg, re.compile(pattern, re.IGNORECASE))
    for grp, cname, tvg, pattern in CHANNEL_RULES
]

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE


def fetch_text(url):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20, context=SSL_CTX) as resp:
            return resp.read().decode("utf-8", errors="ignore")
    except Exception as e:
        print(f"[跳过] 拉取失败 {url}: {e}")
        return ""


def probe_stream(url):
    """快速探测线路是否可直连且非伪装报错页，返回毫秒延迟或 None"""
    if not url.startswith(("http://", "https://")):
        return None
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Linux; Android 11; TV) AppleWebKit/537.36",
            "Accept": "*/*",
        },
    )
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT, context=SSL_CTX) as resp:
            status = getattr(resp, "status", 200)
            if status not in (200, 206):
                return None
            chunk = resp.read(512)
            if not chunk:
                return None
            head_lower = chunk[:128].lstrip().lower()
            if head_lower.startswith((b"<html", b"<!doctype", b"<head", b"<title")):
                return None
            clean_path = url.split("?", 1)[0].lower()
            if clean_path.endswith(".m3u8") and b"#EXTM3U" not in chunk:
                return None
            return round((time.monotonic() - t0) * 1000)
    except Exception:
        return None


def normalize_name(raw_name):
    name = raw_name.strip().translate(TRAD_TO_SIMP)
    # 去掉括号内备注、特殊分隔符与空格
    name = re.sub(r"[\[\(（【].*?[\]\)）】]", "", name)
    name = name.replace("—", "-").replace("_", "-").replace(" ", "")
    # 将 CCTV01 / CCTV-01 归一为 CCTV1
    name = re.sub(r"CCTV-?0(\d)", r"CCTV\1", name, flags=re.IGNORECASE)
    # 去掉常见画质与线路后缀
    name = re.sub(
        r"(1080P|720P|4K|8K|FHD|UHD|HD|SD|HEVC|H265|超高清|超清|高清|标清|蓝光|流畅|测试|备用|备|频道)$",
        "",
        name,
        flags=re.IGNORECASE,
    )
    name = re.sub(
        r"(1080P|720P|FHD|UHD|HD|超高清|超清|高清|标清)",
        "",
        name,
        flags=re.IGNORECASE,
    )
    return name.strip("- ")


def is_ipv6_url(url):
    return bool(re.search(r"https?://\[[0-9a-fA-F:]+\]", url))


def clean_url(url):
    url = url.strip()
    if "$" in url:
        url = url.split("$", 1)[0].strip()
    if not url.startswith(("http://", "https://", "rtmp://")):
        return ""
    for bad in URL_BLACKLIST:
        if bad in url:
            return ""
    return url


def parse_content(content):
    entries = []
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#EXTINF"):
            logo_match = re.search(r'tvg-logo="([^"]+)"', line)
            logo = logo_match.group(1) if logo_match else ""
            raw_name = line.split(",", 1)[-1].strip() if "," in line else ""
            j = i + 1
            while j < len(lines) and lines[j].startswith("#"):
                j += 1
            if j < len(lines):
                url = clean_url(lines[j])
                if raw_name and url:
                    entries.append((raw_name, url, logo))
                i = j + 1
                continue
        elif "," in line and not line.startswith("#") and "#genre#" not in line:
            parts = line.split(",", 1)
            raw_name = parts[0].strip()
            url = clean_url(parts[1])
            if raw_name and url:
                entries.append((raw_name, url, ""))
        i += 1
    return entries


def match_channel(raw_name):
    norm = normalize_name(raw_name)
    for grp, cname, tvg, regex in COMPILED_RULES:
        if regex.match(norm):
            return grp, cname, tvg
    # 兜底捕获其他名称不规则的江门地方频道
    if "江门" in norm:
        return "广东与本地", norm, norm
    return None


def load_custom_pinned():
    pinned = defaultdict(list)
    if os.path.exists("custom_extra.txt"):
        with open("custom_extra.txt", "r", encoding="utf-8") as f:
            for raw_name, url, logo in parse_content(f.read()):
                matched = match_channel(raw_name)
                if matched:
                    pinned[matched].append((url, logo))
    return pinned


def filter_and_sort_ipv4(channels_data):
    """测速排优 + 保留国内可信源兜底（防止 GitHub 海外节点误杀国内限定央视流）"""
    if not ENABLE_PROBE:
        return

    unique_urls = set()
    for bucket in channels_data.values():
        for url, _, _ in bucket["v4"][:MAX_CANDIDATES_TO_PROBE]:
            unique_urls.add(url)

    print(f"[测速开始] 共检测 {len(unique_urls)} 条去重 IPv4 线路...")
    latency_map = {}
    with ThreadPoolExecutor(max_workers=PROBE_WORKERS) as pool:
        future_map = {pool.submit(probe_stream, u): u for u in unique_urls}
        for fut in as_completed(future_map):
            u = future_map[fut]
            ms = fut.result()
            if ms is not None:
                latency_map[u] = ms

    print(f"[测速结束] 海外可直连线路 {len(latency_map)}/{len(unique_urls)} 条")

    for key, bucket in channels_data.items():
        alive = []
        trusted_fallback = []
        for url, logo, is_trusted in bucket["v4"]:
            if url in latency_map:
                alive.append((latency_map[url], url, logo))
            elif is_trusted:
                trusted_fallback.append((url, logo))

        alive.sort(key=lambda x: x[0])
        selected = [(u, lg) for _, u, lg in alive[:MAX_IPV4_PER_CHANNEL]]
        # 如果海外直连测速结果不足上限，自动用上游已验效的国内线路补齐
        if len(selected) < MAX_IPV4_PER_CHANNEL:
            need = MAX_IPV4_PER_CHANNEL - len(selected)
            selected.extend(trusted_fallback[:need])
        bucket["v4_final"] = selected


def write_m3u(filename, channel_order, channels_data, mode="dual"):
    tz_cn = timezone(timedelta(hours=8))
    now_str = datetime.now(tz_cn).strftime("%Y-%m-%d %H:%M:%S")
    out = [
        f'#EXTM3U x-tvg-url="{EPG_URL}"',
        f"# 自动更新时间 (UTC+8): {now_str} | 模式: {mode}",
    ]
    total_links = 0
    matched_channels = 0

    for key in channel_order:
        grp, cname, tvg = key
        v4_list = channels_data[key].get(
            "v4_final", [(u, lg) for u, lg, _ in channels_data[key]["v4"]]
        )[:MAX_IPV4_PER_CHANNEL]
        v6_list = [(u, lg) for u, lg, _ in channels_data[key]["v6"]][:MAX_IPV6_PER_CHANNEL]
        pinned_list = channels_data[key]["pinned"]

        if mode == "ipv4":
            urls = pinned_list + v4_list
        elif mode == "ipv6":
            urls = pinned_list + v6_list
        else:
            urls = pinned_list + (v6_list + v4_list if PREFER_IPV6 else v4_list + v6_list)

        if not urls:
            continue
        matched_channels += 1
        for url, upstream_logo in urls:
            logo = upstream_logo if upstream_logo.startswith("http") else f"{LOGO_BASE}{tvg}.png"
            out.append(f'#EXTINF:-1 tvg-id="{tvg}" tvg-name="{tvg}" tvg-logo="{logo}" group-title="{grp}",{cname}')
            out.append(url)
            total_links += 1

    with open(filename, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    print(f"[生成完成] {filename}: 共 {matched_channels} 个频道, {total_links} 条线路")


def main():
    channels_data = defaultdict(lambda: {"pinned": [], "v4": [], "v6": [], "seen": set()})
    channel_order = [(grp, cname, tvg) for grp, cname, tvg, _ in CHANNEL_RULES]

    pinned = load_custom_pinned()
    for key, items in pinned.items():
        if key not in channel_order:
            channel_order.append(key)
        for url, logo in items:
            if url not in channels_data[key]["seen"]:
                channels_data[key]["seen"].add(url)
                channels_data[key]["pinned"].append((url, logo))

    for is_trusted, src in UPSTREAM_SOURCES:
        text = fetch_text(src)
        if not text:
            continue
        for raw_name, url, logo in parse_content(text):
            matched = match_channel(raw_name)
            if not matched:
                continue
            if matched not in channel_order:
                channel_order.append(matched)
            bucket = channels_data[matched]
            if url in bucket["seen"]:
                continue
            bucket["seen"].add(url)
            if is_ipv6_url(url):
                bucket["v6"].append((url, logo, is_trusted))
            else:
                bucket["v4"].append((url, logo, is_trusted))

    filter_and_sort_ipv4(channels_data)

    print("------ 频道抓取统计 ------")
    for key in channel_order:
        v4_n = len(channels_data[key].get("v4_final", []))
        v6_n = len(channels_data[key]["v6"][:MAX_IPV6_PER_CHANNEL])
        print(f"  {key[1]}: IPv4={v4_n}条, IPv6={v6_n}条")

    write_m3u("my_tv.m3u", channel_order, channels_data, mode="dual")
    write_m3u("my_tv_ipv4.m3u", channel_order, channels_data, mode="ipv4")
    write_m3u("my_tv_ipv6.m3u", channel_order, channels_data, mode="ipv6")


if __name__ == "__main__":
    main()
