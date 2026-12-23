"""Deterministic tests for parsing, HTTP and publication. No Internet access."""
import io
import unittest
import ipaddress
from unittest.mock import patch

import playlist as pl
import probe
import update_iptv as app

U = "http://station.test/"
K = pl.ORDER[0]
TS = (b"\x47\x40\x00\x10" + bytes(184)) * 96


class Response:
    def __init__(self, data):
        self.data = data

    def sendall(self, msg):
        self.sent = msg

    def close(self):
        pass

    def settimeout(self, seconds):
        if hasattr(self, "stream") and self.stream.closed:
            raise OSError("socket already closed")

    def makefile(self, *args, **kwargs):
        self.stream = io.BytesIO(self.data)
        return self.stream


def ok(data):
    return Response(b"HTTP/1.1 200 OK\r\nContent-Length: " +
                    str(len(data)).encode() + b"\r\n\r\n" + data)


class File:
    def __init__(self, name="root", contents=None):
        self.name = name
        self.contents = contents if contents is not None else {}

    def __truediv__(self, name):
        return File(self.name + "/" + name, self.contents)

    def is_file(self):
        return self.name in self.contents

    def read_text(self, **options):
        if not self.is_file():
            raise FileNotFoundError
        return self.contents[self.name]

    def save(self, body):
        self.contents[self.name] = body


class Tests(unittest.TestCase):
    def setUp(self):
        self.client = probe.Client(resolver=lambda h: ("8.8.8.8",) if h == "station.test" else ())

    def test_names(self):
        self.assertEqual(len(set(pl.ORDER)), 37)
        for key in pl.ORDER:
            for label in key[1:]:
                self.assertEqual(pl.match(label), key)
        for label, result in [("央視5+ HD", "CCTV5+"), ("鳳凰衛視資訊台", "凤凰资讯"),
                              ("TVB翡翠臺", "翡翠台"), ("江門二套", "江门侨乡生活"),
                              ("江门文旅", "江门文旅")]:
            self.assertEqual(pl.match(label)[2], result)
        for name in ("CCTV18", "CCTV8K", "江门广告", "湖南卫视"):
            self.assertIsNone(pl.match(name))

    def test_parsing(self):
        raw = '\ufeff#EXTM3U\n#EXTINF:-1,CCTV2\n#EXTINF:-1 tvg-id="a,b",CCTV1\n'
        raw += '#EXTVLCOPT:x\n' + U + 'a?x=1,2$备注\n广东卫视,' + U + 'b\n'
        self.assertEqual(list(pl.entries(raw)), [(K, U+"a?x=1,2"), (pl.match("广东卫视"), U+"b")])

    def test_dual_stack_and_pins(self):
        rows = [(2, 1, 6, "", ("8.8.8.8", 80)), (10, 1, 6, "", ("2606:4700:4700::1111", 80)),
                (2, 1, 6, "", ("127.0.0.1", 80))]
        with patch("probe.socket.getaddrinfo", return_value=rows):
            self.assertEqual(probe.Client().families("https://dns.test/"), {4, 6})
            self.assertNotIn("127.0.0.1", probe.resolve("dns.test"))
        bucket = {K: {"pin6": [U+"p"], "auto4": [U+"a", U+"b"], "auto6": [U+"b", U+"c"]}}
        out = pl.render(bucket)
        def names(txt):
            return "".join(url[-1] for _, url in pl.entries(txt))
        self.assertEqual(names(out["dual"]), "pabc")
        self.assertEqual(names(out["4"]), "ab")
        self.assertEqual(names(out["6"]), "pbc")
        self.assertEqual(names(pl.render(bucket, True)["dual"]), "pbca")

    def test_blocked(self):
        for host in ("127.0.0.1", "169.254.169.254", "10.1.2.3", "192.168.1.2", "::1",
                     "fc00::1", "::ffff:127.0.0.1", "ff02::1", "198.18.0.5"):
            self.assertFalse(probe.resolve(host))
        for url in ("file:///x", U+"a b", "http://user:pass@station.test/", U+"ad.m3u8"):
            self.assertFalse(pl.clean(url))
        resp = Response(b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1/\r\n\r\n")
        with patch("probe.socket.create_connection", return_value=resp) as connect:
            with self.assertRaises(ValueError):
                self.client.get(U, 4)
            self.assertEqual(connect.call_count, 1)

    def test_virtual_dns(self):
        synthetic = (ipaddress.ip_address("198.18.12.2"),)
        with patch("probe.system_ips", return_value=synthetic), patch(
                "probe.lookup_record", side_effect=[("8.8.8.8",), ("2606:4700:4700::1111",)]) as dns:
            self.assertEqual(probe.resolve("station.example.org"), ())
            self.assertEqual(probe.resolve_source("station.example.org"), ())
            self.assertFalse(probe.virtual_domain("198.18.12.2"))
            self.assertFalse(probe.virtual_domain("local.lan"))
            self.assertEqual(dns.call_count, 0)
            probe.resolve_public.cache_clear()
            addrs = probe.resolve_public("station.example.org")
            self.assertEqual(addrs, ("8.8.8.8", "2606:4700:4700::1111"))
            self.assertEqual(dns.call_count, 2)
            probe.resolve_public.cache_clear()

    def test_http_hls(self):
        responses = [Response(b"HTTP/1.1 302 Found\r\nLocation: /master\r\n\r\n"),
                     ok(b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=128\nv/list.m3u8\n"),
                     ok(b"#EXTM3U\n#EXTINF:4,\nseg.ts\n"), ok(TS)]
        with patch("probe.socket.create_connection", side_effect=responses):
            self.assertGreater(probe.sample(self.client, U, 4)[1], 0)
        self.assertIn(b"GET /v/seg.ts ", responses[-1].sent)

    def test_bad_media(self):
        for data in (b"<html>"+b"G"*1024, b"#EXTM3U\n",
                     b"#EXTM3U\n#EXT-X-KEY:METHOD=AES-128\n#EXTINF:1,\nseg.ts"):
            with patch("probe.socket.create_connection", return_value=ok(data)):
                with self.assertRaises(ValueError):
                    probe.sample(self.client, U, 4)
        steps = [ok(b"#EXTM3U\n#EXTINF:4,\nseg.ts\n"), Response(b"HTTP/1.1 404 Missing\r\n\r\n")]
        with patch("probe.socket.create_connection", side_effect=steps):
            with self.assertRaises(ValueError):
                probe.sample(self.client, U, 4)

    def test_ranking(self):
        urls = [U+str(n) for n in range(12)]
        def measurement(client, url, fam):
            n = int(url.split("/")[-1])
            if not n:
                raise TimeoutError
            return 100*n, 1000/n
        history = {app.line_id(urls[1], 4): {"quality": 0.0}, app.line_id(urls[2], 4): {"quality": 1.0}}
        with patch("update_iptv.sample", measurement):
            groups, state, report = app.probe_all({(K, 4): urls, (K, 6): urls}, None, history, 3, 10)
        self.assertEqual(report["passed"], 22)
        self.assertEqual(groups[K]["auto4"][0], urls[2])
        self.assertEqual(groups[K]["auto6"][0], urls[1])
        self.assertEqual([len(groups[K][k]) for k in ["auto4", "auto6"]], [6, 4])
        self.assertNotIn(U, str(state))

    @patch("playlist.atomic", File.save)
    def test_threshold(self):
        folder = File()
        first = pl.render({k: {"auto4": [U+"v4"], "auto6": [U+"v6"]} for k in pl.ORDER[:5]})
        pl.publish(folder, first)
        for count in [0, 2, 4]:
            newer = pl.render({k: {"auto4": [U+"new"]} for k in pl.ORDER[:count]})
            status = pl.publish(folder, newer)
            self.assertEqual(status["dual"], "updated" if count == 4 else "kept")
            self.assertEqual(status["6"], "kept")
            self.assertEqual((folder/pl.FILES["6"]).read_text(), first["6"])

    @patch("builtins.print")
    @patch("playlist.atomic", File.save)
    @patch("update_iptv.atomic", File.save)
    def test_pipeline(self, log):
        root = File()
        secret = U+"private"
        (root/"custom_extra.txt").save("CCTV1,"+secret)
        upstream = ("CCTV1,"+U+"ok\n央視1,"+U+"ok\n江门综合,"+U+"jm\n").encode()
        with patch("probe.socket.create_connection", side_effect=[ok(upstream), ok(TS), ok(TS)]):
            self.assertEqual(app.run(root, app.arguments([]), self.client, [U]), 0)
        public = (root/"my_tv.m3u").read_text()
        self.assertEqual(public.count("#EXTINF:"), 2)
        self.assertNotIn(secret, public)
        self.assertFalse((root/"my_tv_ipv6.m3u").is_file())
        with patch("probe.socket.create_connection", return_value=ok(TS)):
            self.assertEqual(app.run(root, app.arguments(["--local"]), self.client), 0)
        self.assertEqual(next(pl.entries((root/".local"/"my_tv.m3u").read_text())), (K, secret))
        self.assertNotIn(secret, (root/".local"/"last_run.json").read_text())
        self.assertNotIn(secret, str(log.call_args_list))
        with patch("probe.socket.create_connection", side_effect=TimeoutError):
            self.assertEqual(app.run(root, app.arguments([]), self.client, [U]), 2)
        self.assertEqual(public, (root/"my_tv.m3u").read_text())
