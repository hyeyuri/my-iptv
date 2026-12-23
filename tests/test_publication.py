"""Publication checks and retry policy for the update script."""
import unittest
from unittest.mock import patch
import update_iptv as app
from playlist import ORDER


class PublishAndRetry(unittest.TestCase):
    def test_auth_query_filter(self):
        url = "https://media.example.org/live/"
        for arg in ("auth=123", "livekey=x", "Token=a", "%61uth=x", "X-Amz-Signature=1"):
            self.assertFalse(app.publishable(url + "?" + arg))
        self.assertTrue(app.publishable(url + "?streamid=42"))

    def test_retry_last_success(self):
        url = "https://media.example.org/live/one"
        prior = {app.line_id(url, 4): {"ms": 200, "quality": 0.65}}
        with patch("update_iptv.sample", side_effect=[TimeoutError, (210, 85)]) as sample:
            grouped, state, report = app.probe_all({(ORDER[0], 4): [url]}, None, prior, 1, 10)
        self.assertEqual(sample.call_count, 2)
        self.assertEqual(grouped[ORDER[0]]["auto4"], [url])
        self.assertEqual(report["retried"], 1)
        self.assertEqual(report["passed"], 1)
        self.assertEqual(state[app.line_id(url, 4)]["ms"], 210)
