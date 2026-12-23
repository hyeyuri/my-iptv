"""Build public lists, or merge verified personal lines into a local-only copy."""
from __future__ import annotations

import argparse
import hashlib
import json
import time
from collections import defaultdict, Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from itertools import zip_longest
from pathlib import Path
from urllib.parse import urlsplit, parse_qsl

import channels as cfg
from playlist import entries, render, publish, atomic, FILES, ORDER, valid_names
from probe import Client, sample, ERRORS, LIMIT, resolve, resolve_public

ROOT = Path(__file__).resolve().parent
CAP = {4: cfg.MAX_IPV4_PER_CHANNEL, 6: cfg.MAX_IPV6_PER_CHANNEL}


SENSITIVE_FIELDS = {"access_token", "token", "auth", "auth_key", "authkey", "apikey",
                    "api_key", "password", "passwd", "livekey", "signature", "sig", "sign",
                    "key", "session", "sessionid", "secret", "x-amz-signature", "wssecret"}


def publishable(url):
    # Local playback may use signed links from public feeds. Do not republish them.
    return not any(k.lower() in SENSITIVE_FIELDS for k, _ in
                   parse_qsl(urlsplit(url).query, keep_blank_values=True))


def read_sources(client, sources):
    def fetch(pair):
        i, url = pair
        try:
            try:
                data, _ = client.get(url, limit=LIMIT, strict=True)
            except OSError:
                data, _ = client.get(url, limit=LIMIT, strict=True)
            hits = list(entries(data.decode("utf-8-sig", "replace")))
            return hits, {"source": i, "matches": len(hits)}
        except ERRORS as exc:
            return [], {"source": i, "error": type(exc).__name__}

    with ThreadPoolExecutor(max_workers=5) as pool:
        rows = list(pool.map(fetch, enumerate(sources, 1)))
    return [r[0] for r in rows], [r[1] for r in rows]


def interleave(batches):
    for row in zip_longest(*batches):
        for item in row:
            if item is not None:
                yield item


def line_id(url, family):
    return hashlib.sha256(f"{family}:{url}".encode("utf-8")).hexdigest()


def candidates(batches, client, history, pinned=False):
    """Balance hosts and sources before limiting the number of playback attempts."""
    by_channel = defaultdict(dict)
    for key, url in interleave(batches):
        if pinned or len(by_channel[key]) < 120:
            by_channel[key][url] = None
    urls = list(dict.fromkeys(url for group in by_channel.values() for url in group))
    # Resolve each hostname only once, even when many channels share a CDN.
    representatives = {urlsplit(u).hostname: u for u in urls}
    with ThreadPoolExecutor(max_workers=10) as pool:
        families = dict(zip(representatives, pool.map(client.families, representatives.values())))
    addresses = {u: families[urlsplit(u).hostname] for u in urls}
    todo = {}
    for key, group in by_channel.items():
        for fam in (4, 6):
            hosts = defaultdict(list)
            for url in group:
                if fam in addresses[url]:
                    hosts[urlsplit(url).hostname].append(url)
            if not hosts:
                continue
            if pinned:
                chosen = [url for url in group if fam in addresses[url]]
            else:
                chosen = list(interleave(list(hosts.values())))
                chosen.sort(key=lambda u: -history.get(line_id(u, fam), {}).get("quality", 0.5))
                chosen = chosen[:2 * CAP[fam]]
            todo[key, fam] = chosen
    return todo, len(urls)


def probe_all(todo, client, previous, workers, budget, pinned=False):
    """Only a current successful media response qualifies for publication."""
    deadline = time.monotonic() + budget
    jobs = list(dict.fromkeys(interleave([[(url, fam) for url in group]
                                           for (_, fam), group in todo.items()])))
    failures = Counter()
    repeated = Counter()

    def attempt(job):
        if time.monotonic() >= deadline:
            return None, "budget"
        try:
            return sample(client, *job), None
        except ERRORS as exc:
            if previous.get(line_id(*job), {}).get("ms") is not None and time.monotonic() < deadline:
                repeated[job] = 1
                try:
                    return sample(client, *job), None
                except ERRORS as retry_exc:
                    return None, type(retry_exc).__name__
            return None, type(exc).__name__

    success, state = {}, {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for job, (measurement, error) in zip(jobs, pool.map(attempt, jobs)):
            hid = line_id(*job)
            old = previous.get(hid, {})
            if error:
                failures[error] += 1
            if error == "budget":
                if old:
                    state[hid] = old
                continue
            quality = round(0.7 * old.get("quality", 0.5) + 0.3 * int(not error), 4)
            state[hid] = {"quality": quality}
            if measurement:
                ms, speed = measurement
                state[hid].update(ms=ms, kib_s=speed)
                success[job] = (quality, ms, speed)

    def score(job):
        quality, ms, speed = success[job]
        return 0.5 * quality + 0.3 / (1 + ms / 1000) + 0.2 * speed / (speed + 128)

    groups = defaultdict(dict)
    for (key, fam), urls in todo.items():
        good = [u for u in urls if (u, fam) in success]
        if not pinned:
            good.sort(key=lambda u: -score((u, fam)))
            good = good[:CAP[fam]]
        if good:
            groups[key][("pin" if pinned else "auto") + str(fam)] = good
    return groups, state, {"scheduled": len(jobs), "passed": len(success), "retried": len(repeated), "failed": dict(failures)}


def read_history(folder):
    try:
        obj = json.loads((folder / "history.json").read_text(encoding="utf8"))
        return {k: v for k, v in obj.items() if isinstance(v, dict)
                and isinstance(v.get("quality"), (int, float)) and 0 <= v["quality"] <= 1}
    except (OSError, ValueError, AttributeError):
        return {}


def run(root, args, client=None, sources=None):
    folder = root / ".local" if args.local else root
    previous = read_history(folder)
    report = {"utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "mode": "local" if args.local else "public"}
    if args.local:
        path = root / "custom_extra.txt"
        if not path.is_file():
            print("缺少 custom_extra.txt，未更改本地订阅。")
            return 2
        batches = [list(entries(path.read_text(encoding="utf-8-sig")))]
    else:
        batches, report["sources"] = read_sources(client or Client(15), sources or cfg.UPSTREAM_SOURCES)
        print("各上游匹配条数", [item.get("matches", item.get("error")) for item in report["sources"]], flush=True)
    if args.for_pages:
        original = sum(map(len, batches))
        batches = [[(key, u) for key, u in group if publishable(u)] for group in batches]
        report["excluded_signed_entries"] = original - sum(map(len, batches))
    public_dns = not args.local and not args.system_dns_only
    client = client or Client(args.timeout, resolver=resolve_public if public_dns else resolve)
    report["dns"] = "public_fallback_on_virtual_dns" if public_dns else "system_only"
    matched = {key for batch in batches for key, url in batch}
    report["matched_channels"] = len(matched)
    report["not_in_sources"] = [key[1] for key in ORDER if key not in matched]
    todo, report["unique_urls"] = candidates(batches, client, previous, args.local)
    print("待测线路（按地址和协议族去重）", len({(url, fam) for (_, fam), urls in todo.items() for url in urls}), flush=True)
    groups, state, report["probes"] = probe_all(todo, client, previous, args.workers, args.budget, args.local)
    report["probes"]["by_family"] = {}
    for fam in (4, 6):
        ids = {line_id(url, fam) for (_, version), urls in todo.items() if version == fam for url in urls}
        report["probes"]["by_family"][str(fam)] = {
            "unique_candidates": len(ids),
            "kept_links": sum(len(b.get(k + str(fam), [])) for b in groups.values() for k in ("pin", "auto")),
        }
    if args.local:
        for fam in ("4", "6"):
            path = root / FILES[fam]
            if path.is_file():
                for key, url in entries(path.read_text(encoding="utf-8-sig")):
                    groups[key].setdefault("auto" + fam, []).append(url)
    lists = render(groups, args.prefer_ipv6)
    status = publish(folder, lists, args.minimum)
    report["playlists"] = {}
    for mode, name in FILES.items():
        actual = (folder / name).read_text(encoding="utf-8-sig") if (folder / name).is_file() else ""
        names = valid_names(actual)
        report["playlists"][name] = {
            "status": status[mode], "new_channels": len(valid_names(lists[mode])),
            "stored_channels": len(names), "stored_lines": actual.count("#EXTINF:"),
            "missing": [key[1] for key in ORDER if key[1] not in names],
        }
        print(f"{name}  {status[mode]}  {len(names)} 个频道  {actual.count('#EXTINF:')} 条线路")
    report["finished_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if status["dual"] == "updated" and state:
        atomic(folder / "history.json", json.dumps(state, sort_keys=True, indent=2) + "\n")
    atomic(folder / "last_run.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    if status["dual"] != "updated":
        print("本次无有效主订阅或频道覆盖率下降过多，未替换主订阅。")
        return 2
    return 0


def arguments(argv=None):
    parser = argparse.ArgumentParser(description="YourTV 订阅生成器")
    parser.add_argument("--for-pages", action="store_true", help="发布前排除常见带认证参数的公开地址")
    parser.add_argument("--system-dns-only", action="store_true", help="禁用公开域名的 HTTPS DNS 后备查询")
    parser.add_argument("--local", action="store_true", help="本机合并私人源，输出至 .local/")
    parser.add_argument("--prefer-ipv6", action="store_true", default=cfg.PREFER_IPV6)
    parser.add_argument("--timeout", type=float, default=4, help="每次媒体 HTTP 请求超时秒数")
    parser.add_argument("--budget", type=int, default=240, help="媒体探测启动时限，秒")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--minimum", type=float, default=0.7, help="保留旧频道的最低比例")
    args = parser.parse_args(argv)
    if args.for_pages and args.local:
        parser.error("私人订阅不能用于 Pages 发布")
    if not (0 < args.timeout <= 30 and 0 < args.budget <= 1200 and
            1 <= args.workers <= 16 and 0 < args.minimum <= 1):
        parser.error("参数超出范围")
    return args


if __name__ == "__main__":
    raise SystemExit(run(ROOT, arguments()))
