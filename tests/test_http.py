"""The HTTP client must be a polite guest: robots.txt, Crawl-delay, Retry-After."""
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from pricewatch.http import Client, Robots, RobotsDisallowed, parse_retry_after

ROBOTS = """
# comment
User-agent: *
Allow: /
Disallow: /private
Disallow: /stores/zon/dp/*/offers-all
Disallow: /*.json$
Allow: /private/open
Crawl-delay: 1

User-agent: PriceWatch-Special
Disallow: /
"""


def test_robots_prefix_wildcard_and_longest_match():
    r = Robots(ROBOTS)
    assert r.crawl_delay == 1.0
    assert r.allowed("/stores/zon/dp/ABC/") is True
    assert r.allowed("/stores/zon/dp/ABC/offers-all") is False        # wildcard in the middle
    assert r.allowed("/stores/zon/dp/ABC/offers-all?x=1") is False
    assert r.allowed("/private/area") is False
    assert r.allowed("/private/open/page") is True                    # longer Allow beats shorter Disallow
    assert r.allowed("/data.json") is False and r.allowed("/data.json.bak") is True   # `$` anchors the end
    assert r.allowed("/anything") is True


def test_robots_empty_or_missing_allows_everything():
    assert Robots("").allowed("/x") and Robots("Disallow:").crawl_delay is None
    assert Robots("User-agent: *\nDisallow:\n").allowed("/x")


def test_robots_our_own_group_beats_star():
    r = Robots("User-agent: *\nDisallow: /a\n\nUser-agent: pricewatch\nDisallow: /b\n")
    assert r.allowed("/a") and not r.allowed("/b")


@pytest.mark.parametrize("value,expected", [("5", 5.0), (" 2.5 ", 2.5), ("0", 0.0), ("-3", 0.0), (None, None), ("", None), ("soon", None)])
def test_parse_retry_after_seconds(value, expected):
    assert parse_retry_after(value) == expected


def test_parse_retry_after_http_date():
    from email.utils import formatdate
    got = parse_retry_after(formatdate(time.time() + 30, usegmt=True))
    assert 25 < got <= 30
    assert parse_retry_after(formatdate(time.time() - 60, usegmt=True)) == 0.0


class Site:
    """A throwaway local server that records when each request arrived."""

    def __init__(self, robots="User-agent: *\nDisallow: /secret\nCrawl-delay: 0.3\n", retry_after=None):
        site = self
        site.hits, site.robots, site.retry_after, site.throttled_once = [], robots, retry_after, False

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                site.hits.append((self.path, time.monotonic()))
                if self.path == "/robots.txt":
                    body, code = site.robots.encode(), 200
                elif self.path == "/limited" and site.retry_after is not None and not site.throttled_once:
                    site.throttled_once = True
                    self.send_response(429)
                    self.send_header("Retry-After", str(site.retry_after))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                else:
                    body, code = b"ok", 200
                self.send_response(code)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()

    def times(self, path):
        return [t for p, t in self.hits if p == path]


@pytest.fixture
def site():
    s = Site()
    yield s
    s.close()


def test_disallowed_url_is_never_requested(site):
    c = Client()
    with pytest.raises(RobotsDisallowed):
        c.get(site.url + "/secret")
    assert site.times("/secret") == []
    assert c.get(site.url + "/fine").text == "ok"


def test_robots_txt_is_fetched_once_even_under_threads(site):
    c = Client()
    ts = [threading.Thread(target=c.get, args=(site.url + f"/p{i}",)) for i in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(site.times("/robots.txt")) == 1


def test_crawl_delay_spaces_requests_across_threads(site):
    c = Client()
    ts = [threading.Thread(target=c.get, args=(site.url + f"/p{i}",)) for i in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    times = sorted(t for p, t in site.hits if p != "/robots.txt")
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert len(times) == 4 and min(gaps) >= 0.25   # Crawl-delay is 0.3 s; allow timer slack


def test_retry_after_is_honoured_before_the_retry():
    s = Site(robots="User-agent: *\nAllow: /\n", retry_after=1)
    try:
        c = Client()
        t0 = time.monotonic()
        r = c.get(s.url + "/limited")
        assert r.status_code == 200
        first, second = s.times("/limited")
        assert second - first >= 0.95                  # waited the full second the server asked for
    finally:
        s.close()


def test_retry_after_pauses_other_requests_to_the_same_host():
    s = Site(robots="User-agent: *\nAllow: /\n", retry_after=1)
    try:
        c = Client()
        t = threading.Thread(target=c.get, args=(s.url + "/limited",))
        t.start()
        time.sleep(0.15)                               # the 429 has been received by now
        c.get(s.url + "/other")                        # must wait out the host-wide hold-off
        t.join()
        limited_first = s.times("/limited")[0]
        assert s.times("/other")[0] - limited_first >= 0.95
    finally:
        s.close()


def test_unreachable_robots_txt_does_not_block_fetching():
    s = Site()
    s.robots = "<html>not robots</html>"
    try:
        assert Client().get(s.url + "/secret").status_code == 200
    finally:
        s.close()


def test_robots_can_be_turned_off_for_tests():
    s = Site()
    try:
        assert Client(respect_robots=False).get(s.url + "/secret").text == "ok"
    finally:
        s.close()


def test_no_control_characters_in_source_files():
    """A stray backspace (from '\b' written through a non-raw string) silently broke a regex once."""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    bad = [f"{p.relative_to(root)}:{i}" for p in list((root / "pricewatch").rglob("*.py")) + list((root / "tests").rglob("*.py"))
           for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
           if any(ord(c) < 32 and c not in "\t\r" for c in line)]
    assert bad == []
