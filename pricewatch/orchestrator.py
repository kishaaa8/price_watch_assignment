"""Orchestrator: runs scout -> fetch -> extract per store, concurrently across stores.

One Client is shared by all workers so cookies and throttling are global. Concurrency is
across stores AND across products within a store (see `workers`).
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed

from .agents import extractor, scout
from .http import Client, RobotsDisallowed
from .models import Observation

log = logging.getLogger("pricewatch")


def scan_store(client: Client, base_url: str, store: str, cfg: dict, workers: int = 4) -> list[Observation]:
    index_url = base_url + cfg["index"]
    urls, notes = scout.discover(client, store, index_url)
    for n in notes:
        log.warning("%s: %s", store, n)
    if not urls:
        return []

    def one(url: str) -> Observation:
        try:
            r = client.get(url, headers={"Referer": index_url})  # as if clicked from the listing page
        except RobotsDisallowed:
            return Observation(store=store, product_id=url.rstrip("/").split("/")[-1], url=url, name="", price_cents=None,
                               currency="", notes=["disallowed by robots.txt"])
        obs = extractor.extract(client, store, cfg["adapter"], url, r.text)
        if r.status_code != 200:
            obs.notes.append(f"HTTP {r.status_code}")
        return obs

    out: list[Observation] = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(one, u): u for u in urls}
        for f in as_completed(futs):
            try:
                out.append(f.result())
            except Exception as e:  # keep the swarm alive
                log.exception("%s: failed %s: %s", store, futs[f], e)
    return sorted(out, key=lambda o: o.product_id)


def scan(cfg: dict, stores: list[str] | None = None, workers: int = 4) -> list[Observation]:
    client = Client()  # politeness (robots.txt Crawl-delay, Retry-After) is built into the client
    targets = {k: v for k, v in cfg["stores"].items() if not stores or k in stores}
    out: list[Observation] = []
    with ThreadPoolExecutor(max_workers=len(targets) or 1) as ex:
        futs = {ex.submit(scan_store, client, cfg["base_url"], name, c, workers): name for name, c in targets.items()}
        for f in as_completed(futs):
            out.extend(f.result())
    return out
