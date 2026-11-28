"""The one HTTP client every connector and the discovery crawler share.

Reliability features, all in one place so no connector has to think about them:
  - per-host minimum request interval (polite rate limiting)
  - retry with exponential backoff + jitter on 429 / 5xx / network errors,
    honoring Retry-After
  - conditional GET via the http_cache table (ETag / If-Modified-Since); a 304
    returns the cached body, so an unchanged board costs almost nothing
  - a per-host circuit breaker: after N consecutive failures the host is left
    alone for a cooldown, so one dead ATS can't stall a whole run
  - a descriptive User-Agent carrying a contact address
"""

from __future__ import annotations

import json
import random
import time
import zlib
from dataclasses import dataclass

import httpx

from . import db
from .config import Config
from .util import utcnow


class FetchError(Exception):
    """Non-retryable or retries-exhausted failure for a single request."""


class CircuitOpen(FetchError):
    """The host's circuit breaker is open; request not attempted."""


class NotFound(FetchError):
    """A definitive 404/410 - the resource is gone. Distinct from a transient
    failure: it never trips the circuit breaker and, for verify(), means
    'not a board' rather than 'try again later'."""


@dataclass
class Response:
    url: str
    status: int
    body: bytes
    from_cache: bool

    def json(self):
        return json.loads(self.body)


class HttpClient:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        # Dedicated connection: the conditional-request cache commits on its own
        # cadence and must never interfere with a sweep's posting transaction.
        self._conn = db.connect(cfg.db_path)
        self._client = httpx.Client(
            timeout=cfg.http_timeout,
            headers={"User-Agent": cfg.user_agent, "Accept": "application/json, */*"},
            follow_redirects=True,
        )
        self._last_request: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._open_until: dict[str, float] = {}

    # -- lifecycle ---------------------------------------------------------
    def close(self) -> None:
        self._client.close()
        self._conn.close()

    def __enter__(self) -> "HttpClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- public ----------------------------------------------------------
    def get(self, url: str, *, params: dict | None = None, conditional: bool = True) -> Response:
        return self._request("GET", url, params=params, conditional=conditional)

    def post_json(self, url: str, body: dict) -> Response:
        return self._request("POST", url, json_body=body, conditional=False)

    def circuit_is_open(self, url: str) -> bool:
        until = self._open_until.get(_host(url))
        return bool(until and time.monotonic() < until)

    def cooldown_left(self) -> float:
        """Seconds until every open circuit on this client may be tried again."""
        now = time.monotonic()
        return max([0.0] + [until - now for until in self._open_until.values()])

    # -- internals -----------------------------------------------------
    def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        conditional: bool = True,
    ) -> Response:
        host = _host(url)
        if self.circuit_is_open(url):
            raise CircuitOpen(f"circuit open for {host}")

        # The cache key MUST include the query string. Greenhouse's verify()
        # asks for ?content=false and list_postings() for ?content=true against
        # the same path - keyed on the bare URL they collide, and a 304 could
        # hand a description-free body to the sweep and wipe every description
        # on that board.
        cache_key = str(httpx.URL(url, params=params)) if params else url

        cache_row = None
        headers: dict[str, str] = {}
        if conditional and method == "GET":
            cache_row = self._conn.execute(
                "SELECT etag, last_modified, body FROM http_cache WHERE url = ?", (cache_key,)
            ).fetchone()
            if cache_row:
                if cache_row["etag"]:
                    headers["If-None-Match"] = cache_row["etag"]
                if cache_row["last_modified"]:
                    headers["If-Modified-Since"] = cache_row["last_modified"]

        attempt = 0
        while True:
            attempt += 1
            self._respect_rate_limit(host)
            try:
                resp = self._client.request(
                    method, url, params=params, json=json_body, headers=headers
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                self._record_failure(host)
                if attempt > self._cfg.http_retries:
                    raise FetchError(f"{method} {url}: {exc!r}") from exc
                self._backoff(attempt)
                continue

            if resp.status_code == 304 and cache_row is not None:
                self._record_success(host)
                return Response(cache_key, 200, _unpack(cache_row["body"]), from_cache=True)

            if resp.status_code == 429 or resp.status_code >= 500:
                self._record_failure(host)
                if attempt > self._cfg.http_retries:
                    raise FetchError(f"{method} {url}: HTTP {resp.status_code}")
                self._backoff(attempt, resp.headers.get("Retry-After"))
                continue

            if resp.status_code in (404, 410):
                # Definitive "gone". The host answered, so this must not trip
                # the breaker and starve sibling requests - but it is not
                # evidence of health either, so leave the counter untouched.
                raise NotFound(f"{method} {cache_key}: HTTP {resp.status_code}")

            if resp.status_code >= 400:
                # Other 4xx (auth, rate-shaping we didn't catch as 429, etc.):
                # not retryable, and likewise neutral for the breaker.
                raise FetchError(f"{method} {cache_key}: HTTP {resp.status_code}")

            self._record_success(host)
            if conditional and method == "GET":
                self._store_cache(cache_key, resp)
            return Response(cache_key, resp.status_code, resp.content, from_cache=False)

    def _respect_rate_limit(self, host: str) -> None:
        last = self._last_request.get(host)
        if last is not None:
            wait = self._cfg.host_min_interval - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
        self._last_request[host] = time.monotonic()

    def _backoff(self, attempt: int, retry_after: str | None = None) -> None:
        if retry_after:
            try:
                time.sleep(min(float(retry_after), 120.0))
                return
            except ValueError:
                pass
        base = min(2.0 ** attempt, 60.0)
        time.sleep(base * (0.5 + random.random()))

    def _record_success(self, host: str) -> None:
        self._failures[host] = 0
        self._open_until.pop(host, None)

    def _record_failure(self, host: str) -> None:
        n = self._failures.get(host, 0) + 1
        self._failures[host] = n
        if n >= self._cfg.circuit_threshold:
            self._open_until[host] = time.monotonic() + self._cfg.circuit_cooldown

    def _store_cache(self, url: str, resp: httpx.Response) -> None:
        etag = resp.headers.get("ETag")
        last_modified = resp.headers.get("Last-Modified")
        if not etag and not last_modified:
            self._conn.execute("DELETE FROM http_cache WHERE url = ?", (url,))
        else:
            # Board payloads run to several MB and compress ~8x; a stored body
            # is only ever read back to answer a 304, so keeping it packed is free.
            self._conn.execute(
                "INSERT INTO http_cache (url, etag, last_modified, body, fetched_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(url) DO UPDATE SET etag=excluded.etag, "
                "last_modified=excluded.last_modified, body=excluded.body, "
                "fetched_at=excluded.fetched_at",
                (url, etag, last_modified, zlib.compress(resp.content, 6), utcnow()),
            )
        self._conn.commit()


def _host(url: str) -> str:
    return httpx.URL(url).host


def _unpack(body: bytes | None) -> bytes:
    if not body:
        return b""
    try:
        return zlib.decompress(body)
    except zlib.error:
        return body  # legacy uncompressed cache row
