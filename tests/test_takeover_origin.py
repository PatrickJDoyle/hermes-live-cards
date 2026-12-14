#!/usr/bin/env python3
"""Browser takeover: which saved login may be typed into which page. Pure functions, no browser."""
import sys, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from inproc import load  # noqa: E402


class TestSameOrigin(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        load()
        from apps import takeover
        cls.same = staticmethod(takeover._same_origin)

    def test_default_ports_and_case_are_the_same_origin(self):
        for a, b in (("https://shop.example", "https://shop.example:443"), ("http://shop.example:80", "http://shop.example"),
                     ("https://Shop.Example", "https://shop.example"), ("HTTPS://shop.example:443/", "https://SHOP.example/login?next=1#x"),
                     ("http://127.0.0.1:8080", "http://127.0.0.1:8080/login"), ("http://[::1]:8080", "http://[::1]:8080/"),
                     ("https://shop.example:", "https://shop.example"), (" https://shop.example ", "https://shop.example")):
            self.assertTrue(self.same(a, b), (a, b)); self.assertTrue(self.same(b, a), (b, a))

    def test_anything_else_is_a_different_origin(self):
        for a, b in (("https://shop.example", "http://shop.example"),               # scheme
                     ("https://shop.example", "https://shop.example:8443"),         # port
                     ("http://shop.example:443", "https://shop.example"), ("https://shop.example:80", "http://shop.example"),
                     ("https://shop.example", "https://www.shop.example"), ("https://shop.example", "https://shop.example.evil.example"),
                     ("https://shop.example", "https://shop.example."),             # a browser keeps these apart too
                     ("https://shop.example", "https://shop.example@evil.example"), # userinfo: the host is evil.example
                     ("https://shop.example", "https://shop.example:443@evil.example"),
                     ("https://shop.example", "https://evil.example\\@shop.example"), ("https://shop.example", "https://shop.example\\.evil.example"),
                     ("https://shop.example", "https://evil.example#@shop.example"), ("https://shop.example", "https://evil.example/https://shop.example"),
                     ("https://shop.example", "//shop.example"), ("https://shop.example", "shop.example"),
                     ("https://shop.example", "javascript://shop.example/%0aalert(1)"), ("https://shop.example", "wss://shop.example"),
                     ("https://shop.example", "https://shop.example:99999"), ("https://shop.example", "https://shop.example:x"),
                     ("https://shop.example", "https://shop.example\t.evil.example"), ("https://shop.example", ""), ("https://shop.example", None)):
            self.assertFalse(self.same(a, b), (a, b)); self.assertFalse(self.same(b, a), (b, a))

    def test_a_url_with_userinfo_or_no_origin_never_matches_even_itself(self):
        for u in ("https://user@shop.example", "https://user:pw@shop.example", "https://@shop.example", "file:///etc/passwd", "about:blank",
                  "data:text/html,x", "ftp://shop.example", "https://", "https://:443", "https://-shop.example", "https://shop_example\\", "", None):
            self.assertFalse(self.same(u, u), u)


if __name__ == "__main__":
    unittest.main(verbosity=2)
