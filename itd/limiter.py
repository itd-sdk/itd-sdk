"""Rate limiter

How the server limits requests (checked with ratelimit_probe):
- sliding window counter: windows of 60s aligned to the wall clock minute,
  estimate = requests_in_previous_window * part_of_previous_window_still_visible + requests_in_current_window,
  request is let through if estimate + 1 <= limit (the model matched 76/76 responses of the probe)
- counters are per IP, requests with a token and without it are counted separately
- counters belong to server rules: many endpoints share one rule (eg the default one with limit 150 covers
  posts/user/{u}, posts/{id}, notifications, profile...). Rules are listed in GROUPS (from ratelimit_probe),
  limit values still come from headers - they change more often than rules. Paths not in GROUPS are grouped by
  the limit value, like in 2.x (two rules with the same limit are then counted together - only longer waits)
- every response has X-RateLimit-Limit / X-RateLimit-Remaining, 429 also has Retry-After and retryAfter in the body
- 429 responses are not counted, so retrying is safe
- requests rejected before the endpoint (eg 401 without token) get a common rule with a huge limit (~70000) - ignored
- actions (likes, comments, follows, reposts, posts) also have per account limits per minute and per hour without
  headers (docs/limits.md of 2.x, comments checked by the probe): 429 with retryAfter inside error while the rule
  above still has remaining. They are in ACTIONS
"""

from collections.abc import Callable
from dataclasses import dataclass
from math import ceil, floor
from re import compile
from threading import Lock
from time import monotonic, sleep, time
from typing import TYPE_CHECKING

from itd.exceptions import LocalRateLimitError, retry_after
from itd.logger import get_logger

if TYPE_CHECKING:
    from itd.request import Response

l = get_logger('limiter')

_UUID = compile(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}')

# server rules (ratelimit_probe, phases groups and writes, 2026-12-22): requests of one group share one counter
# matched against 'METHOD template', ids in templates are {id}. Limits in comments are for reference only
GROUPS = {
    'default': (  # 150
        r'^(GET (posts/user/[^/]+(/liked)?|posts/\{id\}|notifications|profile|platform/announcements|v1/subscription(/methods)?)'
        r'|PUT posts/\{id\}|DELETE posts/\{id\}|POST posts/\{id\}/restore|PATCH comments/\{id\}|DELETE comments/\{id\}'
        r'|POST comments/\{id\}/replies|POST users/follow-status)$'
    ),
    'feed': r'^GET posts$',  # 90
    'comments': r'^GET posts/\{id\}/comments$',  # 80
    'hashtag-posts': r'^GET hashtags/[^/]+/posts$',  # 50
    'users': r'^GET users(/|$)',  # 40
    'notifications-meta': r'^GET notifications/(count|settings)$',  # 40, but not with users
    'auth': r'^GET v1/auth/(sessions|captcha/provider)$',  # 35
    'search': r'^GET search$',  # 25
    'trending': r'^GET hashtags/trending$',  # 13
    'verification': r'^GET verification/status$',  # 6
    'stats': r'^POST posts/stats$',  # 180
    'post-like': r'^(POST|DELETE) posts/\{id\}/like$',  # 85
    'comment-like': r'^(POST|DELETE) comments/\{id\}/like$',  # 22
    'upload': r'^POST files/upload$',  # 15
    'file-delete': r'^DELETE files/\{id\}$',  # 15 (seen only with an invalid id)
    'create-comment': r'^POST posts/\{id\}/comments$',  # 14
    'follow': r'^(POST|DELETE) users/[^/]+/follow$',  # 7
    'create-post': r'^POST posts$',  # 5
}

# action limits per account, without X-RateLimit headers: 'METHOD template' regex, per minute, per hour (docs/limits.md of 2.x).
# Counted by an exact log (oldest request + window): retryAfter of comments in the probe matched it to a second.
# Only doing the action is counted (unlike/unfollow are not in the table)
ACTIONS = {
    'like': (r'^POST (posts|comments)/\{id\}/like$', 30, 200),  # likes of posts and comments together (not checked)
    'comment': (r'^POST (posts/\{id\}/comments|comments/\{id\}/replies)$', 5, 75),  # comments and replies together
    'follow': (r'^POST users/[^/]+/follow$', 5, 20),
    'repost': (r'^POST posts/\{id\}/repost$', 5, 25),
    'post': (r'^POST posts$', 5, 25),
}
_ACTIONS = [(name, compile(pattern), minute, hour) for name, (pattern, minute, hour) in ACTIONS.items()]
_GROUPS = [(name, compile(pattern)) for name, pattern in GROUPS.items()]


class RateLimiter:
    """Limiter of one group of requests (one limit value, with or without token)

    Counts the same estimate as the server: requests sent by us plus requests of other devices behind the same IP,
    which are seen through X-RateLimit-Remaining of responses
    """

    def __init__(self, config: 'LimiterConfig', limit: int, remaining: int):
        self.config = config
        self.limit = limit
        self.sent: list[float] = []  # wall time of requests counted by the server (ours and other devices)
        self.blocked_until = 0.0  # monotonic, set by 429
        self._number = 0  # number of the last request let through
        self._synced = 0  # number of the request whose response was applied last
        self._lock = Lock()
        self._add(limit - remaining)  # spent before us, including the request whose response created the limiter

    @property
    def capacity(self) -> int:
        """How many requests per window this limiter allows itself"""
        return self.limit

    # server model

    def _estimate(self, at: float, skew: float) -> float:
        window = self.config.window
        u = at + skew
        start = floor(u / window) * window
        prev = sum(1 for t in self.sent if start - window <= t + skew < start)
        cur = sum(1 for t in self.sent if start <= t + skew <= u)
        return prev * (1 - (u - start) / window) + cur

    def estimate(self, at: float | None = None) -> float:
        """Server estimate of used requests (worst of possible server clock skews)"""
        at = time() if at is None else at
        return max(self._estimate(at, 0), self._estimate(at, self.config.clock_margin))

    def _free_at(self, now: float, skew: float, capacity: int) -> float:
        """Earliest wall time when estimate + 1 <= capacity, if nothing else is sent"""
        window = self.config.window
        u = now + skew
        start = floor(u / window) * window
        prev = sum(1 for t in self.sent if start - window <= t + skew < start)
        cur = sum(1 for t in self.sent if start <= t + skew <= u)
        if prev * (1 - (u - start) / window) + cur + 1 <= capacity:
            return now
        if cur + 1 <= capacity and prev:  # previous window fades out during this one
            return start + window * (1 - (capacity - 1 - cur) / prev) - skew
        # next window: this one becomes the previous
        return start + window + max(0.0, window * (1 - (capacity - 1) / cur)) - skew

    def _delay(self) -> float:
        """Seconds to wait before the next request (called under lock)"""
        now = time()
        self.sent = [t for t in self.sent if t > now - 2 * self.config.window - self.config.clock_margin]
        capacity = max(self.capacity, 1)
        free_at = max(self._free_at(now, 0, capacity), self._free_at(now, self.config.clock_margin, capacity))
        return max(free_at - now, self.blocked_until - monotonic(), 0)

    def _add(self, count: float, at: float | None = None) -> None:
        at = time() if at is None else at
        self.sent.extend([at] * max(ceil(count - 1e-9), 0))

    def _take(self) -> int:
        """Count the request we are going to send (called under lock)"""
        self._add(1)
        self._number += 1
        return self._number

    # interface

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
            _wait(self.config, delay, block)  # short naps: a response from another thread may update the state meanwhile

    def sync(self, limit: int, remaining: int, number: int | None = None) -> None:
        """Correct the estimate by response headers: whatever the server counted above ours was sent by other devices

        Args:
            number (int | None): Number of the request (from acquire), older responses are skipped
        """
        with self._lock:
            if number is not None:
                if number <= self._synced:
                    return
                self._synced = number
            self.limit = limit
            # server remaining = limit - ceil(estimate after the request), so its estimate is above limit - remaining - 1
            # (requests sent after this one are already in our estimate - so it never goes below the server)
            self._add(limit - remaining - 1 - self.estimate())

    def on_limit(self, retry_after: float) -> None:
        """429 received: the window is full for the server"""
        with self._lock:
            self._add(self.limit - self.estimate())
            self.blocked_until = max(self.blocked_until, monotonic() + retry_after)


class ActionLimiter:
    """Fixed limits counted by an exact log: allowed if fewer than limit requests in the last window, for every window

    Args:
        limits: (window, limit) pairs, eg [(60, 5), (3600, 75)]
    """

    def __init__(self, config: 'LimiterConfig', limits: list[tuple[float, int]]):
        self.config = config
        self.limits = limits
        self.sent: list[float] = []
        self.blocked_until = 0.0
        self._lock = Lock()

    def _delay(self) -> float:
        now = monotonic()
        margin = self.config.clock_margin  # the server logs the request a bit later than we send it
        self.sent = [t for t in self.sent if t > now - max(window for window, _ in self.limits) - margin]
        delay = self.blocked_until - now
        for window, limit in self.limits:
            last = [t for t in self.sent if t > now - window - margin]
            if len(last) >= limit:
                delay = max(delay, last[-limit] + window + margin - now)
        return max(delay, 0)

    def delay(self) -> float:
        with self._lock:
            return self._delay()

    def acquire(self, block: bool = True) -> None:
        while True:
            with self._lock:
                delay = self._delay()
                if delay <= 0:
                    self.sent.append(monotonic())
                    return
            _wait(self.config, delay, block)

    def on_limit(self, retry_after: float) -> None:
        with self._lock:
            self.blocked_until = max(self.blocked_until, monotonic() + retry_after)


def _wait(config: 'LimiterConfig', delay: float, block: bool) -> None:
    """Nap before checking the limiter again, or raise if the caller does not wait (or the wait is too long)"""
    if not block or delay > config.max_retry_after:
        raise LocalRateLimitError(delay)
    sleep(min(delay, 1))


class SmoothRateLimiter(RateLimiter):
    """Uses a part of the limit and spreads requests evenly over the window

    Args:
        share: Part of the limit to use (0.5 leaves a half for other devices behind the same IP)
    """

    def __init__(self, config: 'LimiterConfig', limit: int, remaining: int, share: float = 1):
        self.share = share
        self.last_request = 0.0
        super().__init__(config, limit, remaining)

    @property
    def capacity(self) -> int:
        return max(floor(self.limit * self.share), 1)

    @property
    def interval(self) -> float:
        return self.config.window / self.capacity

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
    limiter: Callable[..., RateLimiter] | None = None  # None - do not limit (429 is still retried), RateLimiter or smooth(share)
    block: bool = True  # False - raise LocalRateLimitError instead of sleeping (eg for apps with UI)
    retries: int = 3  # how many times to repeat a request after 429 (0 for apps with UI)
    max_retry_after: float = 120  # longer waits are not done - RateLimitError (LocalRateLimitError for own limits) is raised
    ignore_limit_above: int = 10_000  # common server rule (~70000) is not a limit of the endpoint
    window: float = 60
    clock_margin: float = 2  # server clock may be ahead (probe showed ~1.5s)


class Limiters:
    """Limiters of all groups. Limits are per IP, so one instance is shared by every client of the app"""

    def __init__(self, config: LimiterConfig | None = None):
        self.config = config or LimiterConfig()
        self._limits: dict[str, int] = {}  # template -> limit, learned from responses (for paths not in GROUPS)
        self._limiters: dict[str, RateLimiter] = {}  # 'group auth|anon' or 'limit:N auth|anon' -> limiter
        self._actions: dict[str, ActionLimiter] = {}  # 'action account' -> limiter, limits from ACTIONS
        self._blocked: dict[str, float] = {}  # template -> monotonic time: 429 of an unknown limit blocks only its requests
        self._lock = Lock()

    @staticmethod
    def template(method: str, path: str, template: str | None = None) -> str:
        """Request template: given by the caller or the path with ids replaced"""
        return f'{method.upper()} {template or _UUID.sub("{id}", path)}'

    def _limit_of(self, template: str) -> int | None:
        if (limit := self._limits.get(template)) is not None:
            return limit
        # unknown path: take the limit of a known path of the same shape (users/a -> users/b)
        method, path = template.split(' ', 1)
        parts = path.split('/')
        similar = {
            limit
            for known, limit in self._limits.items()
            if known.split(' ', 1)[0] == method
            and len(other := known.split(' ', 1)[1].split('/')) == len(parts)
            and other[0] == parts[0]
            and sum(a != b for a, b in zip(other, parts)) == 1
        }
        return similar.pop() if len(similar) == 1 else None

    @staticmethod
    def group(template: str) -> str | None:
        return next((name for name, pattern in _GROUPS if pattern.match(template)), None)

    def _group_key(self, template: str, limit: int | None) -> str | None:
        if group := self.group(template):
            return group
        return None if limit is None else f'limit:{limit}'

    def key(self, template: str, auth: bool) -> str | None:
        """Limiter key, None if the request is not in GROUPS and its limit is not known yet"""
        group = self._group_key(template, self._limit_of(template))
        return None if group is None else f'{group} {"auth" if auth else "anon"}'

    def _action_for(self, template: str, account: str | None) -> ActionLimiter | None:
        """Limiter of the action, account - client name (action limits are per account, not per IP)"""
        action = next(((name, minute, hour) for name, pattern, minute, hour in _ACTIONS if pattern.match(template)), None)
        if action is None or self.config.limiter is None:
            return None
        name, minute, hour = action
        key = f'{name} {account or "anon"}'
        with self._lock:
            if key not in self._actions:
                window = self.config.window
                self._actions[key] = ActionLimiter(self.config, [(window, minute), (window * 60, hour)])
            return self._actions[key]

    def acquire(self, key: str | None, template: str | None = None, account: str | None = None) -> int | None:
        """Wait for the limiters of the request (or raise LocalRateLimitError if config.block is False)

        Returns:
            int | None: Number of the request for update(), None if there is no limiter of the key yet
        """
        if template is not None:
            while (blocked := self._blocked.get(template, 0) - monotonic()) > 0:
                _wait(self.config, blocked, self.config.block)
            if action := self._action_for(template, account):
                action.acquire(self.config.block)
        limiter = self._limiters.get(key) if key else None
        return None if limiter is None else limiter.acquire(self.config.block)

    def update(self, template: str, auth: bool, response: 'Response', key: str | None = None, number: int | None = None, account: str | None = None) -> None:
        """Apply rate limit headers of the response

        Args:
            key (str | None): Key the request was acquired with - number is valid only for its limiter
        """
        if self.config.limiter is None:
            return
        limit = _int(response.headers.get('x-ratelimit-limit'))
        remaining = _int(response.headers.get('x-ratelimit-remaining'))
        if limit is not None and limit > self.config.ignore_limit_above:
            limit = remaining = None

        limiter = None
        if limit is not None and remaining is not None:
            new_key = f'{self._group_key(template, limit)} {"auth" if auth else "anon"}'
            with self._lock:
                self._limits[template] = limit
                limiter = self._limiters.get(new_key)
                created = limiter is None
                if limiter is None:
                    limiter = self._limiters[new_key] = self.config.limiter(self.config, limit, remaining)
                    l.debug('new limiter %s', new_key)
            if not created:  # new limiter already took remaining in __init__
                if limit != limiter.limit and not new_key.startswith('limit:'):
                    l.warning(
                        'rate limit group %s: %s has limit %s, others had %s - server rules changed? (GROUPS in itd/limiter.py)',
                        new_key,
                        template,
                        limit,
                        limiter.limit,
                    )
                limiter.sync(limit, remaining, number if key == new_key else None)

        if response.status_code == 429:
            wait = retry_after(response)
            if limiter is not None and not remaining:  # the rule from headers is exhausted
                limiter.on_limit(wait)
            elif action := self._action_for(template, account):  # rule still has remaining - it is an action limit
                action.on_limit(wait)
            else:
                l.warning('429 on %s while its rate limit is not exhausted - unknown limit, ACTIONS in itd/limiter.py', template)
                self._blocked[template] = monotonic() + wait

    def delay(self, method: str, path: str, auth: bool, template: str | None = None, account: str | None = None) -> float:
        """How long a request would wait now (nothing is taken). 0 if its limit is not known yet"""
        template = self.template(method, path, template)
        key = self.key(template, auth)
        limiter = self._limiters.get(key) if key else None
        action = self._action_for(template, account)
        return max(limiter.delay() if limiter else 0, action.delay() if action else 0, self._blocked.get(template, 0) - monotonic(), 0)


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
