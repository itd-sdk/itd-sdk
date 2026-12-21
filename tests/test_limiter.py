from threading import Thread
from time import monotonic

import pytest

from itd.app import App, AppConfig
from itd.client import Client
from itd.exceptions import LocalRateLimitError, RateLimitError
from itd.limiter import LimiterConfig, SmoothRateLimiter, smooth
from itd.request import Request

FAST = {'window': 2, 'clock_margin': 0.05}  # windows of the fake server


def app_with(name: str, **limiter) -> App:
    return App(name, AppConfig(limiter=LimiterConfig(**FAST | limiter)))


def trending(client: Client, n: int) -> list[int]:
    return [client.send_request(Request('get', 'hashtags/trending')).status_code for _ in range(n)]


def test_burst_all_requests_pass(server, connect):
    client = connect(app_with('burst').new_client('main'))

    assert trending(client, 16) == [200] * 16  # 16 requests with limit 5 per 2s window: limiter waits, caller sees only successes
    assert server.count(429) <= 3  # probes at the start of a window may hit 429 (not counted by server), retried inside


def test_smooth_has_no_429(server, connect):
    client = connect(app_with('smooth', limiter=SmoothRateLimiter).new_client('main'))

    trending(client, 2)  # first response tells the limit
    start = monotonic()
    assert trending(client, 8) == [200] * 8
    assert server.count(429) == 0
    assert monotonic() - start >= 7 * 2 / (5 - 1) - 0.1  # spaced by window / (limit - 1)


def test_smooth_share_leaves_room(server, connect):
    client = connect(app_with('share', limiter=smooth(0.5)).new_client('main'))

    trending(client, 1)
    limiter = client.limiters._limiters['GET hashtags/trending anon']
    assert limiter.interval == pytest.approx(2 / (5 * 0.5 - 1))


def test_clients_of_app_share_limiter(server, connect):
    """Limits are per IP: two accounts of one app must not overrun the server together"""
    app = app_with('shared')
    clients = [connect(app.new_client(name)) for name in ('a', 'b', 'c')]
    results: list[int] = []

    threads = [Thread(target=lambda c=c: results.extend(trending(c, 6))) for c in clients]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert results == [200] * 18
    assert len({id(limiter) for limiter in app.limiters._limiters.values()}) == 1  # one limiter (may be under path and learned scope keys)
    # probes at window borders may get 429 (not counted by server, retried inside); with 2s windows thread timing noise
    # is noticeable, so the bound is loose - what matters is that every request above succeeded
    assert server.count(429) <= 6


def test_with_and_without_token_are_separate(server, connect):
    app = app_with('auth')
    anon = connect(app.new_client('anon'))
    authed = connect(app.new_client('authed'))
    authed.authorize(access='eyAAAA.access')

    trending(anon, 1)
    trending(authed, 1)

    assert set(app.limiters._limiters) == {'GET hashtags/trending anon', 'GET hashtags/trending auth'}


def test_common_huge_limit_is_ignored(server, connect):
    """401 without token comes with the common server rule (70000) - it is not the limit of users/me"""
    client = connect(app_with('huge').new_client('main'))

    client._send(Request('get', 'users/me'))

    assert client.limiters._limiters == {}


def test_scope_from_429_joins_paths(server, connect):
    """users/a and users/b are one counter on server - after 429 they share one limiter"""
    client = connect(app_with('scope', retries=0).new_client('main'))
    statuses = [client._send(Request('get', f'users/u{i}')).status_code for i in range(6)]

    assert 429 in statuses
    limiters = client.limiters
    assert limiters.key('get', 'users/zzz', False) == '^/api/users/[^/]+:GET anon'
    assert limiters._limiters['^/api/users/[^/]+:GET anon'] is limiters._limiters[f'GET users/u{statuses.index(429)} anon']


def test_rate_limit_error_has_retry_after(server, connect):
    client = connect(app_with('error', limiter=None, retries=0).new_client('main'))

    with pytest.raises(RateLimitError) as error:
        trending(client, 10)

    assert 0 < error.value.retry_after <= 2  # from top-level retryAfter, not from error (it is a string there)
    assert error.value.scope == '^/api/hashtags/trending:GET'


def test_no_block_raises_before_sending(server, connect):
    client = connect(app_with('noblock', block=False).new_client('main'))

    with pytest.raises(LocalRateLimitError) as error:
        trending(client, 10)

    assert error.value.retry_after > 0
    assert server.count(429) <= 1  # stopped locally, did not keep hammering the server


def test_one_app_per_process():
    app = App('first')

    with pytest.raises(RuntimeError, match='one script = one app'):
        App('second')
    assert App.current() is app


def test_client_without_app_uses_app_limiters(server, connect):
    app = app_with('standalone')
    client = connect(Client('solo'))

    trending(client, 1)

    assert client.limiters is app.limiters
    assert 'GET hashtags/trending anon' in app.limiters._limiters
