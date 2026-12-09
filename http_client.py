"""
HTTP helper with retry, exponential backoff, jitter and rate-limit
handling for the public market-data APIs.

Behaviour
  * network errors / timeouts / HTTP 5xx : retried with backoff
  * HTTP 429                              : waits Retry-After (or backoff)
  * HTTP 451 / 403 (region / WAF block)   : GeoBlockedError, never retried
  * other 4xx                             : ApiError, never retried
  * optional body_check(data) -> True     : body-level rate limit (Twelve
                                            Data returns code 429 in JSON)

Nothing here logs request URLs, headers or parameters, so API keys cannot
leak through error messages.
"""

import logging
import random
import time

import requests

logger = logging.getLogger("MarketScope.Http")


class ApiError(RuntimeError):
    pass


class RateLimitError(ApiError):
    pass


class GeoBlockedError(ApiError):
    pass


class TransientApiError(ApiError):
    pass


# Patched in tests so that no real waiting happens.
_sleep = time.sleep
_random = random.random


def _parse_retry_after(value):
    if value is None:
        return None

    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None

    return seconds if seconds >= 0 else None


def backoff_delay(attempt, base_delay, max_delay):
    delay = min(max_delay, base_delay * (2 ** (attempt - 1)))
    return delay + _random() * base_delay * 0.5


def request_json(
    url,
    *,
    params=None,
    headers=None,
    timeout=15,
    max_attempts=4,
    base_delay=1.0,
    max_delay=30.0,
    label="api",
    body_check=None,
    before_attempt=None,
):
    last_error = None

    for attempt in range(1, max_attempts + 1):
        if before_attempt is not None:
            before_attempt()

        retry_wait = None

        try:
            response = requests.get(
                url,
                params=params,
                headers=headers,
                timeout=timeout,
            )

        except (
            requests.Timeout,
            requests.ConnectionError,
        ) as exc:
            last_error = TransientApiError(
                f"{label}: network error "
                f"({type(exc).__name__})"
            )
            logger.warning(
                "%s attempt %s/%s: network error (%s)",
                label,
                attempt,
                max_attempts,
                type(exc).__name__,
            )

        except requests.RequestException as exc:
            raise ApiError(
                f"{label}: request failed ({type(exc).__name__})"
            ) from None

        else:
            status = response.status_code

            if status in (451, 403):
                raise GeoBlockedError(
                    f"{label}: blocked by provider (HTTP {status})"
                )

            if status == 429:
                retry_wait = _parse_retry_after(
                    response.headers.get("Retry-After")
                )
                last_error = RateLimitError(
                    f"{label}: rate limited (HTTP 429)"
                )
                logger.warning(
                    "%s attempt %s/%s: rate limited (HTTP 429)",
                    label,
                    attempt,
                    max_attempts,
                )

            elif status >= 500:
                last_error = TransientApiError(
                    f"{label}: server error (HTTP {status})"
                )
                logger.warning(
                    "%s attempt %s/%s: server error (HTTP %s)",
                    label,
                    attempt,
                    max_attempts,
                    status,
                )

            elif status != 200:
                raise ApiError(
                    f"{label}: unexpected HTTP {status}"
                )

            else:
                try:
                    data = response.json()

                except ValueError:
                    raise ApiError(
                        f"{label}: invalid JSON response"
                    ) from None

                if body_check is not None and body_check(data):
                    last_error = RateLimitError(
                        f"{label}: rate limited (provider message)"
                    )
                    logger.warning(
                        "%s attempt %s/%s: rate limited "
                        "(provider message)",
                        label,
                        attempt,
                        max_attempts,
                    )

                else:
                    return data

        if attempt < max_attempts:
            delay = backoff_delay(attempt, base_delay, max_delay)

            if retry_wait is not None:
                delay = min(max(retry_wait, delay), max_delay)

            _sleep(delay)

    raise last_error or ApiError(f"{label}: request failed")


class RateLimiter:
    """Sliding-window limiter: at most max_calls per period seconds."""

    def __init__(
        self,
        max_calls,
        period=60.0,
        clock=time.monotonic,
        sleeper=None,
    ):
        import threading
        from collections import deque

        self.max_calls = max(1, int(max_calls))
        self.period = float(period)
        self.clock = clock
        self.sleeper = sleeper
        self._calls = deque()
        self._lock = threading.Lock()

    def acquire(self):
        sleeper = self.sleeper or _sleep

        while True:
            with self._lock:
                now = self.clock()

                while (
                    self._calls
                    and now - self._calls[0] >= self.period
                ):
                    self._calls.popleft()

                if len(self._calls) < self.max_calls:
                    self._calls.append(now)
                    return

                wait = self.period - (now - self._calls[0])

            sleeper(max(wait, 0.01))
