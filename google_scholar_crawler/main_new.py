#!/usr/bin/env python3
"""Fetch Google Scholar author data and write results/gs_data*.json.

Replacement for main.py. Compared with the old script:
- reads GOOGLE_SCHOLAR_ID from the environment (falls back to a default)
- auto mode: tries a direct connection first, then falls back to rotating
  free proxies (direct is fast when it works, e.g. local runs; CI runners
  are often blocked by Scholar and need the proxy path)
- probes free proxies concurrently via HTTPS CONNECT to scholar.google.com:443
  instead of scholarly's serial plain-HTTP http://httpbin.org/ip check
- loads proxy lists lazily with HTTPS filtering and empty-list/error guards
- fetches all required author sections in a single profile request
- keeps proxy rotation in the outer loop, suppresses scholarly's broken
  closed-client 403 retry, and fails fast on captchas
- validates the author identity and payload before touching existing results
- writes output atomically and exits non-zero on failure so CI shows red
  instead of silently keeping stale data
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
import random
import socket
import sys
import tempfile
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests
from fp.fp import FreeProxy
from scholarly import ProxyGenerator, scholarly
from scholarly.data_types import AuthorSource

MAX_RETRIES = 10
MAX_PROXY_RETRIES = 15
RETRY_DELAY = 60  # seconds between direct-connection retries
DEFAULT_SCHOLAR_ID = "x47f3O4AAAAJ"
FILL_SECTIONS = ["basics", "indices", "counts", "publications"]

PROBE_TARGET_HOST = "scholar.google.com"
PROBE_TARGET_PORT = 443
PROBE_TIMEOUT = 3.0
PROBE_BATCH_SIZE = 20
PROBE_WORKERS = 20
FALLBACK_FEED_TIMEOUT = 10
FALLBACK_FEED_LIMIT = 200
FALLBACK_PROXY_FEEDS = (
    (
        "monosans/proxy-list",
        "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    ),
    (
        "proxifly/free-proxy-list",
        "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/http/data.txt",
    ),
)

RESULTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("scholar-crawler")


class CaptchaDetected(RuntimeError):
    pass


def probe_https_connect(
    proxy: str,
    target_host: str = PROBE_TARGET_HOST,
    target_port: int = PROBE_TARGET_PORT,
    timeout: float = PROBE_TIMEOUT,
) -> bool:
    """Return True if proxy establishes an HTTPS CONNECT tunnel to target."""
    try:
        parsed = urlparse(proxy if "://" in proxy else f"http://{proxy}")
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return False
    if not host or not port:
        return False

    request = (
        f"CONNECT {target_host}:{target_port} HTTP/1.1\r\n"
        f"Host: {target_host}:{target_port}\r\n"
        f"Accept: */*\r\n"
        f"\r\n"
    ).encode("ascii")

    deadline = time.monotonic() + timeout
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            sock.settimeout(remaining)
            sock.sendall(request)

            data = b""
            while b"\n" not in data and len(data) < 4096:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                sock.settimeout(remaining)
                chunk = sock.recv(1024)
                if not chunk:
                    break
                data += chunk
    except OSError:
        return False

    status_line = data.split(b"\n", 1)[0].rstrip(b"\r")
    parts = status_line.split(None, 2)
    if len(parts) < 2 or not parts[0].startswith(b"HTTP/"):
        return False
    try:
        code = int(parts[1])
    except ValueError:
        return False
    return 200 <= code < 300


class ManagedProxyGenerator(ProxyGenerator):
    """Apply dependency compatibility fixes and leave rotation to the caller."""

    def has_proxy(self) -> bool:
        # Returning True keeps retry/backoff control in our outer loop and
        # prevents scholarly's _get_page() from entering its broken 403
        # self._new_session() path (which closes the client without updating
        # its local session reference) or sleeping 60-120s on DOSException.
        return True

    def _check_proxy(self, proxies) -> bool:
        # Proxies yielded by _fp_coroutine have already passed the HTTPS
        # CONNECT probe to scholar.google.com:443. Skip scholarly's flaky
        # plain-HTTP http://httpbin.org/ip check.
        return any(
            proxies.get(key) for key in ("http", "https", "http://", "https://")
        )

    def _iter_proxy_sources(self, timeout: float):
        fp_sources = (
            ("sslproxies.org", False, False),
            ("free-proxy-list.net", True, True),
        )
        seen = set(self._dirty_freeproxies)

        def normalize_and_dedupe(raw_list, shuffle=False, limit=None):
            fresh = []
            for entry in raw_list:
                entry = entry.strip()
                if not entry:
                    continue
                if "://" in entry:
                    scheme, entry = entry.split("://", 1)
                    if scheme.lower() not in ("http", "https"):
                        continue
                entry = entry.rstrip("/")
                if entry and entry not in seen:
                    seen.add(entry)
                    fresh.append(entry)
            if shuffle:
                random.shuffle(fresh)
            if limit is not None:
                fresh = fresh[:limit]
            return fresh

        for label, repeat, https_only in fp_sources:
            try:
                freeproxy = FreeProxy(rand=False, timeout=timeout, https=https_only)
                raw = freeproxy.get_proxy_list(repeat=repeat)
            except Exception as e:
                log.warning("Failed to fetch proxy list from %s: %r", label, e)
                continue
            fresh = normalize_and_dedupe(raw)
            log.info("Loaded %d candidate proxies from %s", len(fresh), label)
            if fresh:
                yield fresh

        for label, url in FALLBACK_PROXY_FEEDS:
            try:
                resp = requests.get(url, timeout=FALLBACK_FEED_TIMEOUT)
                resp.raise_for_status()
                raw = resp.text.splitlines()
            except Exception as e:
                log.warning("Failed to fetch proxy list from %s: %r", label, e)
                continue
            fresh = normalize_and_dedupe(
                raw, shuffle=True, limit=FALLBACK_FEED_LIMIT
            )
            log.info("Loaded %d candidate proxies from %s", len(fresh), label)
            if fresh:
                yield fresh

    def _probe_batch(self, batch: list[str]) -> list[str]:
        workers = min(PROBE_WORKERS, len(batch))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(probe_https_connect, batch))
        return [proxy for proxy, ok in zip(batch, results) if ok]

    def _fp_coroutine(self, timeout=1, wait_time=120):
        if not hasattr(self, "_dirty_freeproxies"):
            self._dirty_freeproxies = set()

        t1 = time.time()
        checked = 0
        passed = 0
        for source_proxies in self._iter_proxy_sources(timeout):
            for start in range(0, len(source_proxies), PROBE_BATCH_SIZE):
                if time.time() - t1 >= wait_time:
                    raise RuntimeError(
                        f"Timed out after {wait_time}s looking for HTTPS proxies "
                        f"(checked {checked}, passed {passed})"
                    )
                batch = [
                    proxy
                    for proxy in source_proxies[start : start + PROBE_BATCH_SIZE]
                    if proxy not in self._dirty_freeproxies
                ]
                if not batch:
                    continue
                checked += len(batch)
                working = self._probe_batch(batch)
                working_set = set(working)
                for proxy in batch:
                    if proxy not in working_set:
                        self._dirty_freeproxies.add(proxy)
                passed += len(working)
                log.info(
                    "HTTPS CONNECT probe batch: %d/%d ready (total %d/%d)",
                    len(working), len(batch), passed, checked,
                )
                for proxy in working:
                    dirty_proxy = yield proxy
                    t1 = time.time()
                    if dirty_proxy:
                        self._dirty_freeproxies.add(dirty_proxy)

        raise RuntimeError(
            f"No working HTTPS proxies available (checked {checked}, passed {passed})"
        )

    def _handle_captcha2(self, url):
        raise CaptchaDetected("Google Scholar requested a captcha")

    def get_next_proxy(self, num_tries=None, old_timeout=3, old_proxy=None):
        return self._session, old_timeout

    def rotate(self, num_tries=None, old_timeout=3, old_proxy=None):
        return super().get_next_proxy(
            num_tries=num_tries,
            old_timeout=old_timeout,
            old_proxy=old_proxy,
        )


def bind_proxy_generator(pg: ManagedProxyGenerator) -> None:
    scholarly.set_retries(1)
    scholarly.use_proxy(pg, pg)


def fetch_author_once(scholar_id: str) -> dict:
    # Fill all required sections in a single profile request instead of
    # search_author_id() + fill(), which fetches the exact same page twice.
    author_stub = {
        "container_type": "Author",
        "filled": [],
        "scholar_id": scholar_id,
        "source": AuthorSource.AUTHOR_PROFILE_PAGE,
    }
    return scholarly.fill(author_stub, sections=FILL_SECTIONS)


def fetch_author_direct(scholar_id: str, retries: int):
    bind_proxy_generator(ManagedProxyGenerator())
    for attempt in range(1, retries + 1):
        try:
            author = fetch_author_once(scholar_id)
            log.info("Direct fetch succeeded on attempt %d/%d", attempt, retries)
            return author
        except Exception as e:
            log.warning("Direct attempt %d/%d failed: %r", attempt, retries, e)
            if attempt < retries:
                time.sleep(RETRY_DELAY)
    return None


def current_proxy(pg: ProxyGenerator):
    return pg._proxies.get("http://") or pg._proxies.get("http")


def rotate_proxy(pg: ManagedProxyGenerator, num_tries: int) -> None:
    old = current_proxy(pg)
    raw = old.split("://", 1)[-1] if old else None
    pg.rotate(num_tries=num_tries, old_proxy=raw)
    bind_proxy_generator(pg)


def fetch_author_via_proxies(scholar_id: str, retries: int):
    pg = ManagedProxyGenerator()
    pg.FreeProxies()
    bind_proxy_generator(pg)

    last_err = None
    for attempt in range(1, retries + 1):
        log.info("Proxy attempt %d/%d via %s", attempt, retries, current_proxy(pg))
        try:
            author = fetch_author_once(scholar_id)
            log.info("Proxy fetch succeeded on attempt %d/%d", attempt, retries)
            return author
        except Exception as e:
            last_err = e
            log.warning("Proxy attempt %d/%d failed: %r", attempt, retries, e)
            if attempt < retries:
                try:
                    rotate_proxy(pg, attempt)
                except Exception as re:
                    log.warning("Proxy rotation failed: %r", re)
                    break
    if last_err is not None:
        raise last_err
    return None


def validate(author: dict, expected_scholar_id: str) -> None:
    if not isinstance(author, dict):
        raise ValueError("payload is not an object")
    missing = [
        k for k in ("name", "scholar_id", "citedby", "publications")
        if k not in author
    ]
    if missing:
        raise ValueError(f"payload missing keys: {missing}")
    if not isinstance(author["name"], str) or not author["name"].strip():
        raise ValueError("author name is empty")
    if author["scholar_id"] != expected_scholar_id:
        raise ValueError(
            f"author id mismatch: requested {expected_scholar_id!r}, "
            f"got {author['scholar_id']!r}"
        )
    citedby = author["citedby"]
    if isinstance(citedby, bool) or not isinstance(citedby, int) or citedby < 0:
        raise ValueError(f"suspicious citedby value: {citedby!r}")

    publications = author["publications"]
    if not isinstance(publications, list) or not publications:
        raise ValueError("publications must be a non-empty list")
    publication_ids = []
    for index, publication in enumerate(publications):
        if not isinstance(publication, dict):
            raise ValueError(f"publication {index} is not an object")
        publication_id = publication.get("author_pub_id")
        if not isinstance(publication_id, str) or not publication_id.strip():
            raise ValueError(f"publication {index} has no author_pub_id")
        publication_ids.append(publication_id)
    if len(set(publication_ids)) != len(publication_ids):
        raise ValueError("publications contain duplicate author_pub_id values")


def write_json_atomic(path: str, data: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode",
        choices=["auto", "direct", "proxy"],
        default="auto",
        help="auto: try direct once, then fall back to rotating free proxies "
             "(default); direct: only direct connection; proxy: only proxies",
    )
    args = parser.parse_args()

    scholar_id = os.environ.get("GOOGLE_SCHOLAR_ID", "").strip() or DEFAULT_SCHOLAR_ID
    log.info("Fetching scholar id %s (mode=%s)", scholar_id, args.mode)

    author = None
    if args.mode in ("auto", "direct"):
        direct_tries = 1 if args.mode == "auto" else MAX_RETRIES
        author = fetch_author_direct(scholar_id, direct_tries)

    if author is None and args.mode in ("auto", "proxy"):
        try:
            author = fetch_author_via_proxies(scholar_id, MAX_PROXY_RETRIES)
        except Exception as e:
            log.error("All proxy attempts failed: %r", e)

    if author is None:
        log.error("Fetch failed; keeping existing results")
        return 1

    try:
        validate(author, scholar_id)
    except ValueError as e:
        log.error("Fetched data failed validation: %s; keeping existing results", e)
        return 1

    author["updated"] = str(datetime.now(timezone.utc))
    author["publications"] = {
        v["author_pub_id"]: v for v in author["publications"]
    }

    os.makedirs(RESULTS_DIR, exist_ok=True)
    data_path = os.path.join(RESULTS_DIR, "gs_data.json")
    write_json_atomic(data_path, author)
    log.info("Wrote %s (citedby=%d, %d publications)",
             data_path, author["citedby"], len(author["publications"]))

    shieldsio = {
        "schemaVersion": 1,
        "label": "citations",
        "message": f"{author['citedby']}",
    }
    shields_path = os.path.join(RESULTS_DIR, "gs_data_shieldsio.json")
    write_json_atomic(shields_path, shieldsio)
    log.info("Wrote %s", shields_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
