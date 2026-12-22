"""Offline tests: no network, data directory is temporary"""

import os
from tempfile import mkdtemp

os.environ['XDG_DATA_HOME'] = mkdtemp(prefix='itd-tests-')  # before importing itd: it computes data path on import

import json
import re
from threading import Lock
from time import time

import pytest
from requests import Response as RequestsResponse
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict

from itd.app import App
from itd.limiter import Limiters, set_shared_limiters


class FakeServer(BaseAdapter):
    """ИТД rate limits as seen in ratelimit_probe logs, but with short windows

    sliding window counter aligned to the wall clock, counter per rule (regex) and with/without token,
    429 is not counted, retryAfter = till the end of the window, unauthorized requests get a common huge limit
    """

    def __init__(self, limits: dict[str, int], window: float = 2, spam: dict[str, int] | None = None):
        super().__init__()
        self.limits = limits  # rule regex -> limit: every path matching the regex shares one counter
        self.spam = spam or {}  # 'METHOD path' regex -> limit: anti-spam by an exact log, no headers of its own
        self.spam_log: dict[tuple[str, bool], list[float]] = {}
        self.window = window
        self.counters: dict[tuple[str, bool, float], int] = {}  # (scope, auth, window start) -> requests
        self.calls: list[tuple[str, int]] = []  # (path, status)
        self._lock = Lock()

    def _status(self, scope: str, auth: bool, limit: int) -> tuple[int, int, float]:
        now = time()
        start = now - now % self.window
        prev = self.counters.get((scope, auth, start - self.window), 0)
        cur = self.counters.get((scope, auth, start), 0)
        estimate = prev * (self.window - (now - start)) / self.window + cur
        if estimate + 1 > limit:
            return 429, 0, start + self.window - now
        self.counters[(scope, auth, start)] = cur + 1
        return 200, max(0, limit - int(-(-(estimate + 1) // 1))), 0

    def _remaining(self, scope: str, auth: bool, limit: int) -> int:
        """Remaining of the rule without counting a request"""
        now = time()
        start = now - now % self.window
        prev = self.counters.get((scope, auth, start - self.window), 0)
        cur = self.counters.get((scope, auth, start), 0)
        return max(0, limit - int(-(-(prev * (self.window - (now - start)) / self.window + cur) // 1)))

    def _spam_wait(self, request_line: str, auth: bool) -> float:
        """Seconds till the anti-spam limit lets the request through, 0 - let through now (and count it)"""
        rule = next((r for r in self.spam if re.match(r, request_line)), None)
        if rule is None:
            return 0
        now = time()
        log = [t for t in self.spam_log.get((rule, auth), []) if t > now - self.window]
        if len(log) >= self.spam[rule]:
            self.spam_log[(rule, auth)] = log
            return log[0] + self.window - now
        self.spam_log[(rule, auth)] = log + [now]
        return 0

    def send(self, request, **kwargs):
        path = re.sub(r'^https://[^/]+', '', request.url.split('?')[0])
        auth = 'Authorization' in request.headers
        with self._lock:
            scope = next((s for s in self.limits if re.match(s, path)), None)
            spam_wait = self._spam_wait(f'{request.method} {path}', auth)
            if spam_wait:  # anti-spam: 429 while the rule still has remaining, retryAfter inside error
                headers = {'Retry-After': str(int(spam_wait) + 1)}
                if scope is not None:
                    headers.update(
                        {'X-RateLimit-Limit': str(self.limits[scope]), 'X-RateLimit-Remaining': str(self._remaining(scope, auth, self.limits[scope]))}
                    )
                status, body = 429, {'error': {'code': 'RATE_LIMIT_EXCEEDED', 'message': 'Слишком много комментариев', 'retryAfter': round(spam_wait, 2)}}
            elif path.startswith('/api/users/me') and not auth:
                status, body, headers = 401, {'error': 'Требуется авторизация'}, {'X-RateLimit-Limit': '70000', 'X-RateLimit-Remaining': '66000'}
            elif scope is None:
                status, body, headers = 200, {'data': {}}, {}
            else:
                limit = self.limits[scope]
                status, remaining, wait = self._status(scope, auth, limit)
                headers = {'X-RateLimit-Limit': str(limit), 'X-RateLimit-Remaining': str(remaining)}
                body = {'data': {}}
                if status == 429:
                    full = f'{scope}:{request.method}'
                    headers.update({'Retry-After': str(int(wait)), 'X-RateLimit-Scope': full})
                    body = {'code': 'RATE_LIMIT_EXCEEDED', 'retryAfter': round(wait, 2), 'error': 'Too Many Requests', 'scope': full}
            self.calls.append((path, status))

        res = RequestsResponse()
        res.status_code = status
        res.headers = CaseInsensitiveDict(headers)
        res._content = json.dumps(body).encode()
        res.url = request.url
        res.request = request
        return res

    def close(self):
        pass

    def count(self, status: int) -> int:
        return sum(1 for _, s in self.calls if s == status)


@pytest.fixture(autouse=True)
def fresh_app():
    """One app per process: every test starts without an app and with clean shared limiters"""
    App._instance = None
    set_shared_limiters(Limiters())
    yield
    App._instance = None
    set_shared_limiters(Limiters())


# like the real server: one default rule for many endpoints, two different rules with the same limit
RULES = {
    r'^/api/hashtags/trending$': 5,
    r'^/api/posts$': 8,  # feed
    r'^/api/users(/|$)': 4,
    r'^/api/notifications/(count|settings)$': 4,  # same limit as users, but another counter
    r'^/api/posts/[0-9a-f-]{36}/comments$': 14,  # creating comments
    r'^/api/(posts/user/[^/]+(/liked)?|posts/[0-9a-f-]{36}|notifications|profile|comments/[0-9a-f-]{36}/replies)$': 6,  # default rule
    r'^/api/other(/|$)': 7,  # not in GROUPS of the limiter
    r'^/api/v1/auth/sessions$': 3,  # one group in GROUPS, but different limits here - rules "changed"
    r'^/api/v1/auth/captcha/provider$': 2,
}


# action limits like on the real server: 5 comments and replies together per window, by an exact log
SPAM = {
    r'^POST /api/(posts/[0-9a-f-]{36}/comments|comments/[0-9a-f-]{36}/replies)$': 5,
    r'^POST /api/other/spam$': 1,  # action limit of another request
}


@pytest.fixture
def server():
    return FakeServer(RULES, window=2, spam=SPAM)


@pytest.fixture
def connect(server):
    def connect(client):
        client.api_session.mount('https://', server)
        return client

    return connect
