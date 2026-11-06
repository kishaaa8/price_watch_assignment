"""Run a page's own inline JavaScript to learn exactly what a browser would send.

Some stores gate content behind a "checking your browser" interstitial whose script computes an answer
and POSTs it. The recipe changes with the deployment (hash, input order, which characters are kept), so
instead of imitating one variant we execute the page's script in an embedded V8 with a tiny browser
stub. There is no network, no file access, and a hard time limit.

How it works without a real browser: `crypto.subtle.digest` is asynchronous, so the stub does not compute
it. It records what the script asked to hash and never resolves. We hash that in Python (`hashlib`) and
run the script again with the answer pre-loaded, until the script reaches `fetch(...)`. That call is
captured, not sent: the caller decides whether and how to send it (politely, through the HTTP client).
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Optional

from bs4 import BeautifulSoup

try:  # an optional speed/robustness feature: without it callers fall back to simpler parsing
    from py_mini_racer import MiniRacer
    from py_mini_racer.py_mini_racer import MiniRacerBaseException
except ImportError:  # pragma: no cover
    MiniRacer = None
    MiniRacerBaseException = Exception

AVAILABLE = MiniRacer is not None
JS_TIMEOUT_MS = 5000
MAX_ROUNDS = 8

PRELUDE = """
var window = this, self = this, globalThis = this;
var __digests = __DIGESTS__, __elements = __ELEMENTS__, __needs = [], __fetches = [], __delays = [];
function __hex(u8) { var s = ""; for (var i = 0; i < u8.length; i++) { s += (u8[i] < 16 ? "0" : "") + u8[i].toString(16); } return s; }
function __unhex(h) { var a = new Uint8Array(h.length / 2); for (var i = 0; i < a.length; i++) { a[i] = parseInt(h.substr(2 * i, 2), 16); } return a; }
function TextEncoder() {}
TextEncoder.prototype.encode = function (str) {
  var s = unescape(encodeURIComponent(String(str))), out = [];
  for (var i = 0; i < s.length; i++) { out.push(s.charCodeAt(i)); }
  return new Uint8Array(out);
};
var crypto = { subtle: { digest: function (alg, data) {
  var name = String(typeof alg === "string" ? alg : alg.name).toUpperCase();
  var bytes = data instanceof Uint8Array ? data : new Uint8Array(data.buffer || data);
  var key = name + "|" + __hex(bytes);
  if (Object.prototype.hasOwnProperty.call(__digests, key)) { return Promise.resolve(__unhex(__digests[key]).buffer); }
  __needs.push([name, __hex(bytes)]);
  return new Promise(function () {});
} } };
function __el(id, info) {
  return { id: id, dataset: info.dataset || {}, textContent: "", innerHTML: "", style: {}, content: "",
           getAttribute: function (n) { return null; }, addEventListener: function () {},
           querySelector: function () { return null; }, querySelectorAll: function () { return []; } };
}
var document = {
  readyState: "complete",
  getElementById: function (id) { return __elements[id] ? __el(id, __elements[id]) : null; },
  querySelector: function (sel) { var m = /^#([\\w-]+)$/.exec(sel); return m && __elements[m[1]] ? __el(m[1], __elements[m[1]]) : null; },
  querySelectorAll: function () { return []; },
  addEventListener: function (ev, fn) { if (ev === "DOMContentLoaded") { Promise.resolve().then(fn); } }
};
function setTimeout(fn, ms) { __delays.push(ms || 0); Promise.resolve().then(fn); return 0; }
function fetch(url, init) {
  __fetches.push({ url: String(url), init: init || {} });
  return Promise.resolve({ ok: true, status: 200, headers: { get: function () { return null; } },
    json: function () { return Promise.resolve({}); }, text: function () { return Promise.resolve(""); } });
}
var location = { reload: function () {}, href: "", pathname: "" };
var navigator = { userAgent: "" };
"""


@dataclass
class Plan:
    """The request a page's script wanted to make."""
    url: str
    method: str = "GET"
    headers: dict = field(default_factory=dict)
    body: Optional[str] = None
    delay: float = 0.0  # seconds the script waited (setTimeout) before making the call


def _camel(name: str) -> str:
    head, *rest = name.split("-")
    return head + "".join(p.title() for p in rest)


def solve_interstitial(html: str) -> Optional[Plan]:
    """Execute the page's inline scripts and return the request they make, or None if that can't be done."""
    if not AVAILABLE:
        return None
    soup = BeautifulSoup(html, "html.parser")
    scripts = [t.get_text() for t in soup.find_all("script") if not t.get("src") and t.get_text().strip()]
    if not scripts:
        return None
    elements = {
        el["id"]: {"dataset": {_camel(k[5:]): v for k, v in el.attrs.items() if k.startswith("data-")}}
        for el in soup.find_all(id=True)
    }
    digests: dict[str, str] = {}
    for _ in range(MAX_ROUNDS):
        ctx = MiniRacer()
        ctx.eval(PRELUDE.replace("__DIGESTS__", json.dumps(digests)).replace("__ELEMENTS__", json.dumps(elements)))
        try:
            for script in scripts:
                ctx.eval(script, timeout=JS_TIMEOUT_MS)
            state = json.loads(ctx.eval("JSON.stringify({needs: __needs, fetches: __fetches, delays: __delays})"))
        except MiniRacerBaseException:
            return None
        if state["fetches"]:
            call = state["fetches"][0]
            init = call["init"] or {}
            return Plan(url=call["url"], method=str(init.get("method") or "GET").upper(), headers=dict(init.get("headers") or {}),
                        body=init.get("body"), delay=sum(state["delays"]) / 1000.0)
        if not state["needs"]:
            return None  # the script finished without ever calling fetch: nothing for us to send
        for alg, hex_bytes in state["needs"]:
            digests[f"{alg}|{hex_bytes}"] = hashlib.new(re.sub(r"[^a-z0-9]", "", alg.lower()), bytes.fromhex(hex_bytes)).hexdigest()
    return None
