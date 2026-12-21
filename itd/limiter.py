"""Rate limiter

How the server limits requests (checked against ratelimit_probe logs, the model matched 76/76 responses):
- sliding window counter: windows of 60s aligned to the wall clock minute,
  estimate = requests_in_previous_window * part_of_previous_window_still_visible + requests_in_current_window
- separate counter for every scope (method + path, server sends it as a regex in X-RateLimit-Scope) and IP,
  requests with a token and without it are counted separately
- every response has X-RateLimit-Limit / X-RateLimit-Remaining, 429 also has Retry-After and retryAfter in the body
- 429 responses are not counted, so retrying after retryAfter is safe
- requests rejected before the endpoint (eg 401 without token) get a common rule with a huge limit (~70000) - ignored
"""

from collections.abc import Callable
from dataclasses import dataclass
from re import Pattern, compile
from threading import Lock
from time import monotonic, sleep, time
from typing import TYPE_CHECKING

from itd.exceptions import LocalRateLimitError, retry_after
from itd.logger import get_logger

if TYPE_CHECKING:
    from itd.request import Response

l = get_logger('limiter')


class RateLimiter:
    """Limiter of one server scope (method + path, with or without token). Base behavior - burst"""

    def __init__(self, config: 'LimiterConfig', limit: int, remaining: int):
        self.config = config
        self.limit = limit
        self.remaining = remaining
        self.blocked_until = 0.0  # monotonic, set by 429 (server retryAfter is exact)
        self.exhausted_until = 0.0  # wall clock, when the limit is expected to free after remaining hit 0
        self._sent = 0  # number of the last request let through
        self._synced = 0  # number of the request whose response was applied last
        self._lock = Lock()

    def _free_at(self) -> float:
        """When a full window lets requests through again (wall clock)"""
        # new window still counts the previous one almost fully: one request frees every window / limit seconds
        # +margin: server clock may be a bit ahead (logs showed ~1.5s)
        now = time()
        return now - now % self.config.window + self.config.window + self.config.window / max(self.limit, 1) + self.config.clock_margin

    def _delay(self) -> float:
        """Seconds to wait before the next request (called under lock)"""
        delay = self.blocked_until - monotonic()
        if self.remaining <= 0:
            delay = max(delay, self.exhausted_until - time())
        return max(delay, 0)

    def _take(self) -> int:
        """Count the request we are going to send (called under lock)"""
        if self.remaining <= 0:  # time has passed while we had no fresh response: this request is a probe, others wait for its answer
            self.exhausted_until = self._free_at()
        self.remaining = max(self.remaining - 1, 0)
        if self.remaining == 0 and self.exhausted_until < time():
            self.exhausted_until = self._free_at()
        self._sent += 1
        return self._sent

    def delay(self) -> float:
        """How long the next request would wait (nothing is taken)"""
        with self._lock:
            return self._delay()

    def acquire(self, block: bool = True) -> int:
        """Wait until the request is allowed and take a slot

        Args:
            block (bool): False - raise LocalRateLimitError instead of waiting

        Returns:
            int: Number of the request, pass it to sync() with the response
        """
        start = monotonic()
        while True:
            with self._lock:
                delay = self._delay()
                if delay <= 0:
                    if monotonic() - start > 0.05:
                        l.info('waited %.1fs (limit %s)', monotonic() - start, self.limit)
                    return self._take()
            if not block:
                raise LocalRateLimitError(delay)
            sleep(min(delay, 1))  # short naps: a response from another thread may update remaining meanwhile

    def sync(self, limit: int, remaining: int, number: int | None = None) -> None:
        """Take the real state from response headers - the counter is shared with every device behind our IP

        Args:
            number (int | None): Number of the request (from acquire). Older responses are skipped,
                requests sent after this one are still in flight and are subtracted
        """
        with self._lock:
            in_flight = 0
            if number is not None:
                if number <= self._synced:
                    return
                self._synced = number
                in_flight = self._sent - number
            self.limit = limit
            self.remaining = max(remaining - in_flight, 0)
            if self.remaining <= 0 and self.exhausted_until < time():
                self.exhausted_until = self._free_at()

    def on_limit(self, retry_after: float) -> None:
        """429 received

        Server retryAfter is the time till the end of the window, but the next window still counts this (full) one -
        so one more window / limit is needed, otherwise the retry right at the window border gets 429 again
        """
        with self._lock:
            self.remaining = 0
            self.exhausted_until = 0
            self.blocked_until = max(self.blocked_until, monotonic() + retry_after + self.config.window / max(self.limit, 1))


class BurstRateLimiter(RateLimiter):
    """Spends the whole limit as fast as possible, then waits for the window to end"""


class SmoothRateLimiter(RateLimiter):
    """Spreads requests evenly over the window

    Args:
        share: Part of the limit to use (0.5 leaves a half for other devices behind the same IP)
    """

    def __init__(self, config: 'LimiterConfig', limit: int, remaining: int, share: float = 1):
        super().__init__(config, limit, remaining)
        self.share = share
        self.last_request = 0.0

    @property
    def interval(self) -> float:
        # -1: with exactly `limit` requests per window the server estimate sits right at the limit and gives 429 sometimes
        return self.config.window / max(self.limit * self.share - 1, 1)

    def _delay(self) -> float:
        return max(super()._delay(), self.last_request + self.interval - monotonic())

    def _take(self) -> int:
        self.last_request = monotonic()
        return super()._take()


def smooth(share: float) -> Callable[..., RateLimiter]:
    """SmoothRateLimiter with a share of the limit, for LimiterConfig(limiter=smooth(0.5))"""
    return lambda config, limit, remaining: SmoothRateLimiter(config, limit, remaining, share)


@dataclass
class LimiterConfig:
    limiter: Callable[..., RateLimiter] | None = BurstRateLimiter  # None - do not limit (429 retries still work)
    block: bool = True  # False - raise LocalRateLimitError instead of sleeping
    retries: int = 3  # how many times to repeat a request after 429
    max_retry_after: float = 120  # longer waits are not retried - RateLimitError is raised
    ignore_limit_above: int = 10_000  # common server rule (~70000) is not a limit of the endpoint
    window: float = 60
    clock_margin: float = 2


class Limiters:
    """Limiters of all scopes. Limits are per IP, so one instance is shared by every client of the app"""

    def __init__(self, config: LimiterConfig | None = None):
        self.config = config or LimiterConfig()
        self._limiters: dict[str, RateLimiter] = {}
        self._scopes: list[tuple[Pattern, str, str]] = []  # (path regex, method, scope) learned from X-RateLimit-Scope
        self._lock = Lock()

    def key(self, method: str, path: str, auth: bool) -> str:
        method, url = method.upper(), f'/api/{path}'
        scope = next((scope for pattern, m, scope in self._scopes if m == method and pattern.match(url)), f'{method} {path}')
        return f'{scope} {"auth" if auth else "anon"}'

    def acquire(self, key: str) -> int | None:
        """Wait for the limiter of the key (or raise LocalRateLimitError if config.block is False)

        Returns:
            int | None: Number of the request for update(), None if the limit is not known yet
        """
        limiter = self._limiters.get(key)
        if limiter is None:  # nothing known yet - first response will tell the limit
            return None
        return limiter.acquire(self.config.block)

    def update(self, key: str, response: 'Response', number: int | None = None) -> None:
        """Apply rate limit headers of the response"""
        limit = _int(response.headers.get('x-ratelimit-limit'))
        remaining = _int(response.headers.get('x-ratelimit-remaining'))
        if limit is None or remaining is None or limit > self.config.ignore_limit_above or self.config.limiter is None:
            return

        with self._lock:
            limiter = self._limiters.get(key)
            if limiter is None:
                limiter = self._limiters[key] = self.config.limiter(self.config, limit, remaining)
                l.debug('new limiter %s limit=%s', key, limit)
        limiter.sync(limit, remaining, number)

        if response.status_code == 429:
            limiter.on_limit(retry_after(response))
            self._learn_scope(key, limiter, response)

    def _learn_scope(self, key: str, limiter: RateLimiter, response: 'Response') -> None:
        """Server tells the real scope only in 429: eg users/a and users/b may be one counter ^/api/users/[^/]+:GET"""
        scope = response.headers.get('x-ratelimit-scope')
        if not scope or ':' not in scope:
            return
        pattern, method = scope.rsplit(':', 1)
        with self._lock:
            if all(s != scope for _, _, s in self._scopes):
                self._scopes.append((compile(pattern), method.upper(), scope))
                l.debug('learned scope %s', scope)
            self._limiters.setdefault(f'{scope} {key.rsplit(" ", 1)[1]}', limiter)  # requests matching the scope continue with this limiter (and its block)


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


_shared = Limiters()


def shared_limiters() -> Limiters:
    """Limiters for clients without an app (App replaces them with its own on creation)"""
    return _shared


def set_shared_limiters(limiters: Limiters) -> None:
    global _shared
    _shared = limiters
