from __future__ import annotations

import random
import time
from typing import Any

import requests


DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
    "Accept-Language": "ja-JP,ja;q=0.9,en-US;q=0.8,en;q=0.7",
}


class HttpRequestError(RuntimeError):
    """Raised when an HTTP request fails or returns a non-success status code."""

    def __init__(self, url: str, status_code: int | None = None, message: str = "") -> None:
        self.url = url
        self.status_code = status_code
        super().__init__(message or f"HTTP error {status_code} for {url}")


class PoliteHttpClient:
    """HTTP client with browser-like headers, polite jitter, and 5xx/timeout retries."""

    def __init__(
        self,
        min_delay: float = 0.0,
        max_delay: float = 0.0,
        timeout: int = 25,
        max_retries: int = 2,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        if extra_headers:
            self.session.headers.update(extra_headers)
        self._has_requested = False

    def _sleep_if_needed(self) -> None:
        if self._has_requested and self.max_delay > 0:
            delay = random.uniform(max(0.0, self.min_delay), self.max_delay)
            if delay > 0:
                time.sleep(delay)
        self._has_requested = True

    def get(
        self,
        url: str,
        *,
        timeout: int | None = None,
        headers: dict[str, str] | None = None,
        polite_delay: bool = False,
    ) -> requests.Response:
        """Perform GET request, retrying transient 5xx/network errors but never retrying 403/404."""
        if polite_delay:
            self._sleep_if_needed()

        req_timeout = timeout or self.timeout
        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            try:
                resp = self.session.get(url, timeout=req_timeout, headers=headers)
                if resp.status_code in (403, 404, 429) or 400 <= resp.status_code < 500:
                    raise HttpRequestError(
                        url,
                        status_code=resp.status_code,
                        message=f"HTTP {resp.status_code} for {url}",
                    )
                if resp.status_code >= 500:
                    raise HttpRequestError(
                        url,
                        status_code=resp.status_code,
                        message=f"Server HTTP {resp.status_code} for {url}",
                    )
                return resp
            except HttpRequestError as exc:
                if exc.status_code is not None and 400 <= exc.status_code < 500:
                    raise
                last_exc = exc
            except requests.RequestException as exc:
                last_exc = exc

            if attempt < self.max_retries:
                time.sleep(1.0 * (attempt + 1))

        if isinstance(last_exc, HttpRequestError):
            raise last_exc
        raise HttpRequestError(url, message=f"Request failed for {url}: {last_exc}")

    def get_text(self, url: str, **kwargs: Any) -> str:
        resp = self.get(url, **kwargs)
        resp.encoding = resp.encoding or "utf-8"
        return resp.text

    def get_json(self, url: str, **kwargs: Any) -> Any:
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.setdefault("Accept", "application/json, text/plain, */*")
        resp = self.get(url, headers=headers, **kwargs)
        return resp.json()
