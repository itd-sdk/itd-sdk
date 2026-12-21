from threading import Thread
from time import monotonic
from uuid import uuid4

import pytest

from itd.app import App, AppConfig
from itd.client import Client
from itd.exceptions import LocalRateLimitError, RateLimitError
from itd.limiter import LimiterConfig, RateLimiter, smooth
from itd.request import Request

FAST = {'window': 2, 'clock_margin': 0.05}  # windows of the fake server


def app_with(name: str, **limiter) -> App:
    return App(name, AppConfig(limiter=LimiterConfig(**{'limiter': RateLimiter, **FAST, **limiter})))


def get(client: Client, path: str, n: int = 1) -> list[int]:
    return [client.send_request(Request('get', path)).status_code for _ in range(n)]


def test_limiter_is_off_by_default(server, connect):
    """Apps with UI do not need a limiter; 429 is still retried after retryAfter"""
    client = connect(App('default').new_client('main'))

    assert get(client, 'hashtags/trending', 8) == [200] * 8
    assert server.count(429) > 0
    assert client.limiters._limiters == {}


def test_all_requests_pass(server, connect):
    client = connect(app_with('all').new_client('main'))

    assert get(client, 'hashtags/trending', 16) == [200] * 16  # limit 5 per 2s window: limiter waits instead of 429
    assert server.count(429) <= 1


def test_smooth_has_no_429(server, connect):
    client = connect(app_with('smooth', limiter=smooth(1)).new_client('main'))

    assert get(client, 'hashtags/trending', 10) == [200] * 10
    assert server.count(429) == 0


def test_smooth_share(server, connect):
    client = connect(app_with('share', limiter=smooth(0.5)).new_client('main'))

    get(client, 'hashtags/trending')
    limiter = client.limiters._limiters['5 anon']
    assert limiter.capacity == 2  # half of 5 - the rest is left for other devices behind the IP
    assert limiter.interval == pytest.approx(1)


def test_same_limit_is_one_limiter(server, connect):
    """Default server rule covers many endpoints with one counter - grouped by the limit value"""
    client = connect(app_with('group').new_client('main'))

    get(client, 'posts/user/someone')
    get(client, f'posts/{uuid4()}')
    get(client, 'profile')

    assert list(client.limiters._limiters) == ['6 anon']


def test_default_rule_has_no_429(server, connect):
    """Different endpoints of one rule would overrun the counter if they had separate limiters"""
    client = connect(app_with('mixed').new_client('main'))
    paths = ['posts/user/someone', 'profile', 'notifications', f'posts/{uuid4()}']

    assert [s for i in range(16) for s in get(client, paths[i % 4])] == [200] * 16
    assert server.count(429) <= 1


def test_two_rules_with_same_limit_are_safe(server, connect):
    """users/* and notifications/count have the same limit but different counters: counted together - only longer waits"""
    client = connect(app_with('two').new_client('main'))

    assert [s for i in range(12) for s in get(client, ['users/someone', 'notifications/count'][i % 2])] == [200] * 12
    assert server.count(429) == 0


def test_different_limits_wait_in_parallel(server, connect):
    """Feed (8) and users (4) in one loop: waits overlap, time is set by the narrower limit, not by their sum"""
    client = connect(app_with('combine').new_client('main'))
    get(client, 'posts')
    get(client, 'users/someone')

    start = monotonic()
    for _ in range(12):
        get(client, 'posts')
        get(client, 'users/someone')
    elapsed = monotonic() - start

    assert server.count(429) <= 1
    assert elapsed < 12 / 4 * 2 * 1.5  # users: 4 per 2s window -> ~6s; burst + wait-for-window-end took ~2x


def test_unknown_username_uses_known_limit(server, connect):
    """Crawling many users must be limited from the first request of each new user"""
    client = connect(app_with('crawl').new_client('main'))
    limiters = client.limiters

    get(client, 'users/first')

    assert limiters.key(limiters.template('get', 'users/second'), False) == '4 anon'
    assert limiters.key(limiters.template('get', f'posts/{uuid4()}'), False) is None  # unknown shape - no guess


def test_template_from_request(server, connect):
    client = connect(app_with('template').new_client('main'))

    client.send_request(Request('get', 'users/someone', template='users/{username}'))

    assert client.limiters._limits == {'GET users/{username}': 4}


def test_clients_of_app_share_limiter(server, connect):
    """Limits are per IP: two accounts of one app must not overrun the server together"""
    app = app_with('shared')
    clients = [connect(app.new_client(name)) for name in ('a', 'b', 'c')]
    results: list[int] = []

    threads = [Thread(target=lambda c=c: results.extend(get(c, 'hashtags/trending', 6))) for c in clients]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert results == [200] * 18
    assert list(app.limiters._limiters) == ['5 anon']
    # first requests go before any limit is known, so a couple of 429 is possible (not counted by server, retried inside)
    assert server.count(429) <= 4


def test_with_and_without_token_are_separate(server, connect):
    app = app_with('auth')
    anon = connect(app.new_client('anon'))
    authed = connect(app.new_client('authed'))
    authed.authorize(access='eyAAAA.access')

    get(anon, 'hashtags/trending')
    get(authed, 'hashtags/trending')

    assert set(app.limiters._limiters) == {'5 anon', '5 auth'}


def test_common_huge_limit_is_ignored(server, connect):
    """401 without token comes with the common server rule (70000) - it is not the limit of users/me"""
    client = connect(app_with('huge').new_client('main'))

    client._send(Request('get', 'users/me'))

    assert client.limiters._limiters == {}
    assert client.limiters._limits == {}


def test_rate_limit_error_has_retry_after(server, connect):
    client = connect(App('error', AppConfig(limiter=LimiterConfig(retries=0, **FAST))).new_client('main'))

    with pytest.raises(RateLimitError) as error:
        get(client, 'hashtags/trending', 10)

    assert 0 < error.value.retry_after <= 2  # from top-level retryAfter, not from error (it is a string there)
    assert error.value.scope == '^/api/hashtags/trending$:GET'


def test_no_block_raises_before_sending(server, connect):
    """Replacement of acquire_limiters: limiter does not sleep, the caller decides when to wait"""
    app = app_with('noblock', block=False, retries=0)
    client = connect(app.new_client('main'))

    with pytest.raises(LocalRateLimitError) as error:
        get(client, 'hashtags/trending', 10)

    assert error.value.retry_after > 0
    assert app.limiters.delay('get', 'hashtags/trending', False) > 0
    assert server.count(429) == 0  # stopped locally, not by the server


def test_one_app_per_process():
    app = App('first')

    with pytest.raises(RuntimeError, match='one script = one app'):
        App('second')
    assert App.current() is app


def test_client_without_app_uses_app_limiters(server, connect):
    app = app_with('standalone')
    client = connect(Client('solo'))

    get(client, 'hashtags/trending')

    assert client.limiters is app.limiters
    assert list(app.limiters._limiters) == ['5 anon']
