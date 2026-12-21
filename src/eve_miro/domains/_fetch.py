"""Cached, fail-closed HTTP GET for domain verification data.

Verification pulls years of public observations. Responses are cached
under ``data/verification_cache`` (gitignored: provider data is not
redistributed) so a rerun is reproducible and does not hammer the
provider. A failed fetch raises ``ProviderError``; nothing is invented.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

import httpx

from eve_miro.errors import ProviderError
from eve_miro.http_proxy import sanitized_proxy_env
from eve_miro.paths import REPO_ROOT

CACHE_DIR = REPO_ROOT / "data" / "verification_cache"
_USER_AGENT = "eve-miro/1.2 (public-data verification; research)"


def cached_get(
    url: str,
    params: dict[str, Any] | None = None,
    *,
    max_age_hours: float | None = 24.0,
    timeout: float = 60.0,
    as_json: bool = True,
    cache_dir: Path | None = None,
    retries: int = 3,
) -> Any:
    """GET with an on-disk cache. ``max_age_hours=None`` caches forever
    (use it for closed historical ranges that can no longer change)."""
    cache_dir = cache_dir or CACHE_DIR
    key = hashlib.sha256(
        (url + "?" + json.dumps(params or {}, sort_keys=True)).encode()
    ).hexdigest()[:24]
    path = cache_dir / f"{key}.{'json' if as_json else 'txt'}"
    if path.is_file() and (
        max_age_hours is None or (time.time() - path.stat().st_mtime) < max_age_hours * 3600
    ):
        text = path.read_text(encoding="utf-8")
        return json.loads(text) if as_json else text
    last: Exception | None = None
    for attempt in range(retries):
        try:
            with sanitized_proxy_env():
                with httpx.Client(timeout=timeout, headers={"User-Agent": _USER_AGENT}) as client:
                    resp = client.get(url, params=params)
            if resp.status_code == 429 or resp.status_code >= 500:
                raise ProviderError(f"HTTP {resp.status_code} from {url}")
            if resp.status_code != 200:
                raise ProviderError(f"HTTP {resp.status_code} from {url}: {resp.text[:200]}")
            text = resp.text
            data = json.loads(text) if as_json else text
            cache_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            return data
        except (httpx.HTTPError, ProviderError, json.JSONDecodeError) as exc:
            last = exc
            time.sleep(2.0 * (attempt + 1))
    raise ProviderError(f"fetch failed after {retries} tries: {url}: {last}")
