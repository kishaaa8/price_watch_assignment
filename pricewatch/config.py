from __future__ import annotations

import os
from pathlib import Path

import yaml


def load_dotenv(path: str | Path = ".env") -> list[str]:
    """Load KEY=VALUE lines from a local .env into os.environ; returns the names it set.

    Convenience for local development. Variables that are already set win, so a real environment
    (CI, the grader) is never overridden by a stray file. Values are never logged.
    """
    p = Path(path)
    if not p.is_file():
        return []
    loaded = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip().removeprefix("export ").strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if key and key not in os.environ:
            os.environ[key] = value
            loaded.append(key)
    return loaded


def load_stores(path: str | Path = "stores.yaml", base_url_override: str | None = None) -> dict:
    cfg = yaml.safe_load(Path(path).read_text())
    if base_url_override:
        cfg["base_url"] = base_url_override
    cfg["base_url"] = cfg["base_url"].rstrip("/")
    return cfg


def load_rules(path: str | Path = "alerts.yaml") -> list[dict]:
    cfg = yaml.safe_load(Path(path).read_text()) or {}
    return cfg.get("rules", [])
