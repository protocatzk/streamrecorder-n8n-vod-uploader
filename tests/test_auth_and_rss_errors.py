import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "vod-uploader"))

from auth_utils import (  # noqa: E402
    build_topic_link,
    is_same_origin_request,
    parse_n8n_webhooks,
    read_netscape_cookie_header,
    verify_internal_token,
)
from rss_errors import (  # noqa: E402
    clean_text,
    detect_platform,
    is_bot_check_error,
    is_live_error,
    is_permanent_error,
    is_video_url,
)


class ExtractedHelpersTests(unittest.TestCase):
    def test_auth_utils(self) -> None:
        self.assertTrue(verify_internal_token({}, None))
        self.assertFalse(verify_internal_token({}, None, require_token=True))
        self.assertFalse(verify_internal_token({}, "tok"))
        self.assertTrue(verify_internal_token({"X-API-Token": "tok"}, "tok"))
        self.assertTrue(verify_internal_token({"Authorization": "Bearer tok"}, "tok"))
        self.assertFalse(verify_internal_token({"Authorization": "Bearer wrong"}, "tok"))

        # Same-Origin / CSRF-Pruefung
        self.assertTrue(is_same_origin_request({}))
        self.assertTrue(is_same_origin_request({"Sec-Fetch-Site": "same-origin"}))
        self.assertFalse(is_same_origin_request({"Sec-Fetch-Site": "cross-site"}))
        self.assertTrue(is_same_origin_request({"Origin": "https://example.org", "Host": "example.org"}))
        self.assertTrue(
            is_same_origin_request({"Origin": "https://pub.example.org", "X-Forwarded-Host": "pub.example.org"})
        )
        self.assertFalse(is_same_origin_request({"Origin": "https://evil.example", "Host": "example.org"}))
        self.assertFalse(is_same_origin_request({"Origin": "null", "Host": "example.org"}))

        hooks = parse_n8n_webhooks("a=https://example.invalid/1\nb=https://example.invalid/2")
        self.assertEqual(hooks, {"a": "https://example.invalid/1", "b": "https://example.invalid/2"})

        self.assertEqual(build_topic_link("@MyChan", "-100123", 9), "https://t.me/MyChan/9")
        self.assertEqual(build_topic_link("", "-100123456", 9), "https://t.me/c/123456/9")

        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tf:
            tf.write("# comment\n.example.com\tTRUE\t/\tTRUE\t0\tsid\tabc123\n")
            path = tf.name
        try:
            self.assertEqual(read_netscape_cookie_header(path), "sid=abc123")
        finally:
            Path(path).unlink(missing_ok=True)

    def test_rss_errors(self) -> None:
        self.assertEqual(detect_platform("https://www.youtube.com/watch?v=1"), "youtube")
        self.assertTrue(is_video_url("https://youtu.be/abc"))
        self.assertFalse(is_video_url("https://example.invalid/page"))
        self.assertTrue(is_live_error(Exception("This live event will begin in 2 hours")))
        self.assertTrue(is_permanent_error(Exception("Video unavailable")))
        self.assertTrue(is_bot_check_error(Exception("Please confirm you're not a bot")))
        self.assertEqual(clean_text("<b>Hello</b> &amp; <i>world</i>"), "Hello & world")


if __name__ == "__main__":
    unittest.main()
