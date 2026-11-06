"""One HTTP client for the whole swarm.

Responsibilities: browser-like headers, cookie persistence, retries on transient failures, and
being a polite guest:
  - robots.txt is fetched once per site and obeyed (Allow/Disallow with `*` and `$` wildcards,
    longest match wins, Crawl-delay);
  - requests to one host are spaced out (the larger of `min_interval` and the site's Crawl-delay),
    across all threads;
  - Retry-After (seconds or an HTTP date) is honoured: nothing is sent to that host until it has passed.
It passes "checking your browser" interstitials by executing the page's own script (see jsrun.py) in an
embedded JS engine, so it follows whatever recipe a deployment uses and needs no real browser. It also behaves like a browser: after an HTML page it fetches the stylesheets and scripts the page links
(once per client), because some sites quietly stop showing prices to sessions that never load them.
Every agent goes through `Client.get`.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from email.utils import parsedate_to_datetime
from typing import Optional
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from . import jsrun

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36 PriceWatch/0.1",
    "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
ROBOT_TOKEN = "pricewatch"  # our product token for `User-agent:` groups in robots.txt
MAX_RETRY_AFTER = 120.0     # never sleep longer than this for one Retry-After
MAX_ASSETS = 8              # per client: a browser-like fetch of page assets, not a crawl


class RobotsDisallowed(Exception):
    """The site's robots.txt forbids fetching this URL."""


class Robots:
    """A parsed robots.txt for one site (the rules that apply to us)."""

    def __init__(self, text: str = ""):
        self.rules: list[tuple[bool, re.Pattern, int]] = []  # (allow, pattern, specificity)
        self.crawl_delay: Optional[float] = None
        groups: list[tuple[list[str], list[tuple[str, str]]]] = []
        agents: list[str] = []
        body: list[tuple[str, str]] = []
        seen_rule = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, _, value = line.partition(":")
            key, value = key.strip().lower(), value.strip()
            if key == "user-agent":
                if seen_rule:  # a new group starts after the previous one had rules
                    groups.append((agents, body))
                    agents, body, seen_rule = [], [], False
                agents.append(value.lower())
            elif key in ("allow", "disallow", "crawl-delay"):
                seen_rule = True
                body.append((key, value))
        if agents:
            groups.append((agents, body))
        # Our own group wins over `*`.
        chosen = [g for g in groups if ROBOT_TOKEN in g[0]] or [g for g in groups if "*" in g[0]]  # exact token, not a look-alike
        for _, rules in chosen:
            for key, value in rules:
                if key == "crawl-delay":
                    try:
                        self.crawl_delay = float(value)
                    except ValueError:
                        pass
                elif value:  # an empty Disallow means "allow everything"
                    self.rules.append((key == "allow", self._compile(value), len(value)))

    @staticmethod
    def _compile(path: str) -> re.Pattern:
        anchored = path.endswith("$")
        body = re.escape(path.rstrip("$")).replace(r"\*", ".*")
        return re.compile("^" + body + ("$" if anchored else ""))

    def allowed(self, path_and_query: str) -> bool:
        """Longest matching rule wins; on a tie Allow wins; no match means allowed."""
        best: tuple[int, bool] | None = None
        for allow, pat, spec in self.rules:
            if pat.match(path_and_query) and (best is None or (spec, allow) > best):
                best = (spec, allow)
        return True if best is None else best[1]


def parse_retry_after(value: Optional[str]) -> Optional[float]:
    """Seconds to wait from a Retry-After header: either a number or an HTTP date."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
        return max(0.0, when.timestamp() - time.time())
    except (TypeError, ValueError):
        return None


class Challenge:
    """A "checking your browser" interstitial: hash a token with the path, wait, POST the answer."""

    def __init__(self, token: str, path: str, delay: float, url: str, algorithm: str, length: int, sep: str):
        self.token, self.path, self.delay, self.url, self.algorithm, self.length, self.sep = token, path, delay, url, algorithm, length, sep

    def answer(self) -> str:
        digest = hashlib.new(self.algorithm.replace("-", "").lower(), (self.token + self.sep + self.path).encode()).hexdigest()
        return digest[: self.length]


def parse_challenge(html: str) -> Optional[Challenge]:
    """Recognise the interstitial and read its parameters from the page's own inline script.

    The element carries `data-s` (a one-time token) and `data-p` (the protected path); the script says
    how long to wait, which hash to use, how much of it to send and where to post. Anything the script
    does not state falls back to the values seen in practice.
    """
    if "data-s=" not in html or "data-p=" not in html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    el = soup.find(attrs={"data-s": True, "data-p": True})
    if el is None:
        return None
    js = " ".join(t.get_text() for t in soup.find_all("script"))
    def grab(pattern: str, default: str) -> str:
        m = re.search(pattern, js)
        return m.group(1) if m else default
    algo = grab(r"""digest\(\s*["']\s*(SHA-(?:1|256|384|512))""", "SHA-256")
    delay = float(grab(r"setTimeout\([^,()]+,\s*(\d+)\)", "1300")) / 1000.0
    length = int(grab(r"\.slice\(\s*0\s*,\s*(\d+)\s*\)", "16"))
    sep = chr(int(grab(r"fromCharCode\(\s*(\d+)\s*\)", "124")))
    url = grab(r"""fetch\(\s*["']([^"']+)["']""", el["data-p"].rstrip("/") + "/challenge")
    return Challenge(el["data-s"], el["data-p"], delay, url, algo, length, sep)


def is_interstitial(r: requests.Response) -> bool:
    """A 503 whose body is a page with a script that calls fetch(): a browser check, not an outage."""
    return r.status_code == 503 and "<script" in r.text and "fetch(" in r.text


class Client:
    def __init__(self, min_interval: float = 0.0, timeout: float = 10.0, retries: int = 2, respect_robots: bool = True,
                 load_assets: bool = True):
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=32)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        self.min_interval = min_interval  # seconds between requests to the same host (robots Crawl-delay can raise it)
        self.timeout = timeout
        self.retries = retries
        self.respect_robots = respect_robots
        self.load_assets = load_assets
        self._assets_seen: set[str] = set()
        self._next_slot: dict[str, float] = {}   # host -> earliest monotonic time the next request may start
        self._robots: dict[str, Robots] = {}
        self._lock = threading.Lock()
        self._robots_lock = threading.Lock()
        self._challenge_locks: dict[str, threading.Lock] = {}

    # ------------------------------------------------------------------ politeness
    def _robots_for(self, url: str) -> Robots:
        p = urlparse(url)
        origin = f"{p.scheme}://{p.netloc}"
        with self._robots_lock:  # one fetch per origin even when many threads start together
            if origin not in self._robots:
                text = ""
                try:
                    r = self.session.get(origin + "/robots.txt", timeout=self.timeout)
                    if r.status_code == 200 and "html" not in r.headers.get("content-type", "").lower():
                        text = r.text
                except requests.RequestException:
                    pass  # unreachable robots.txt: treat as no restrictions, like a browser would
                self._robots[origin] = Robots(text)
            return self._robots[origin]

    def check_allowed(self, url: str) -> None:
        if not self.respect_robots:
            return
        p = urlparse(url)
        if not self._robots_for(url).allowed(p.path + (f"?{p.query}" if p.query else "")):
            raise RobotsDisallowed(url)

    def _wait_for_slot(self, url: str) -> None:
        host = urlparse(url).netloc
        interval = self.min_interval
        if self.respect_robots:
            interval = max(interval, self._robots_for(url).crawl_delay or 0.0)
        with self._lock:  # reserve a slot under the lock, sleep outside it
            now = time.monotonic()
            start = max(now, self._next_slot.get(host, 0.0))
            self._next_slot[host] = start + interval
        if start > now:
            time.sleep(start - now)

    def _hold_off(self, url: str, seconds: float) -> None:
        """No request to this host may start for `seconds` (shared by all threads)."""
        host = urlparse(url).netloc
        with self._lock:
            self._next_slot[host] = max(self._next_slot.get(host, 0.0), time.monotonic() + seconds)

    # ------------------------------------------------------------------ browser behaviour
    def _fetch_page_assets(self, page_url: str, html: str) -> None:
        """Fetch the stylesheets and scripts a page links, once each, the way a browser would."""
        host = urlparse(page_url).netloc
        soup = BeautifulSoup(html, "html.parser")
        wanted: list[tuple[str, str]] = []
        for tag in soup.find_all("link", href=True):
            if "stylesheet" in (tag.get("rel") or []):
                wanted.append((urljoin(page_url, tag["href"]), "text/css,*/*;q=0.1"))
        for tag in soup.find_all("script", src=True):
            wanted.append((urljoin(page_url, tag["src"]), "*/*"))
        for url, accept in wanted:
            if urlparse(url).netloc != host:
                continue  # same-origin only: we are imitating page loading, not following third parties
            with self._lock:
                if url in self._assets_seen or len(self._assets_seen) >= MAX_ASSETS:
                    continue
                self._assets_seen.add(url)
            try:
                self.request("GET", url, load_assets=False, headers={"Accept": accept, "Referer": page_url})
            except (RobotsDisallowed, requests.RequestException):
                pass  # a missing asset must never fail the page that linked it

    def reset_session(self) -> None:
        """Forget cookies and fetched assets: a fresh browser profile. Used when a site has flagged this one."""
        self.session.cookies.clear()
        with self._lock:
            self._assets_seen.clear()

    def _solve(self, url: str, html: str, retry_after: Optional[float]) -> bool:
        """Do what the page's script does. Waits at least as long as the script (and any Retry-After).

        The script itself is executed (see jsrun.py), so whatever recipe this deployment uses is followed.
        If no JS engine is available we fall back to reading the common recipe out of the script text.
        """
        plan = jsrun.solve_interstitial(html)
        if plan is None:
            ch = parse_challenge(html)
            if ch is None:
                return False
            plan = jsrun.Plan(url=ch.url, method="POST", headers={"content-type": "application/json"}, delay=ch.delay,
                              body=json.dumps({"s": ch.token, "p": ch.path, "a": ch.answer()}))
        time.sleep(max(plan.delay, retry_after or 0.0) + 0.1)
        p = urlparse(url)
        r = self._send(plan.method, urljoin(f"{p.scheme}://{p.netloc}", plan.url), data=plan.body,
                       headers={**plan.headers, "Referer": url})
        return r.ok

    def _request(self, method: str, url: str, **kw) -> requests.Response:
        """_send plus interstitial handling: solve the challenge once per host at a time, then retry."""
        host = urlparse(url).netloc
        r = self._send(method, url, **kw)
        for _ in range(3):
            if not is_interstitial(r):
                return r
            with self._challenge_locks.setdefault(host, threading.Lock()):
                again = self._send(method, url, **kw)  # another thread may have solved it while we waited
                if is_interstitial(again):
                    self._solve(url, again.text, parse_retry_after(again.headers.get("Retry-After")))
                    again = self._send(method, url, **kw)
            r = again
        return r

    # ------------------------------------------------------------------ requests
    def request(self, method: str, url: str, **kw) -> requests.Response:
        load_assets = kw.pop("load_assets", self.load_assets) and method.upper() == "GET"
        r = self._request(method, url, **kw)
        if load_assets and r.status_code == 200 and "html" in r.headers.get("content-type", "").lower():
            self._fetch_page_assets(url, r.text)
        return r

    def _send(self, method: str, url: str, **kw) -> requests.Response:
        """One logical request: robots check, throttling, and retries on transient errors / Retry-After."""
        self.check_allowed(url)
        kw.setdefault("timeout", self.timeout)
        last_exc: Exception | None = None
        r: requests.Response | None = None
        for attempt in range(self.retries + 1):
            self._wait_for_slot(url)
            try:
                r = self.session.request(method, url, **kw)
            except requests.RequestException as e:  # network blip
                last_exc = e
                time.sleep(0.5 * (attempt + 1))
                continue
            if is_interstitial(r):
                return r  # an interstitial, not an outage: retrying the same URL would only be refused again
            wait = parse_retry_after(r.headers.get("Retry-After"))
            if wait is not None and r.status_code in (429, 503):
                self._hold_off(url, min(wait, MAX_RETRY_AFTER))
                if attempt < self.retries:
                    continue
            elif r.status_code in (429, 503) and attempt < self.retries:
                self._hold_off(url, min(2.0 * 2 ** attempt, 30.0))
                continue
            return r
        if r is not None:
            return r
        raise last_exc  # type: ignore[misc]

    def get(self, url: str, **kw) -> requests.Response:
        return self.request("GET", url, **kw)

    def post(self, url: str, **kw) -> requests.Response:
        return self.request("POST", url, **kw)
