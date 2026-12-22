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
    limiter = client.limiters._limiters['trending anon']
    assert limiter.capacity == 2  # half of 5 - the rest is left for other devices behind the IP
    assert limiter.interval == pytest.approx(1)


def test_group_from_table(server, connect):
    """Default server rule covers many endpoints with one counter - GROUPS puts them into one limiter"""
    client = connect(app_with('group').new_client('main'))

    get(client, 'posts/user/someone')
    get(client, f'posts/{uuid4()}')
    get(client, 'profile')

    assert list(client.limiters._limiters) == ['default anon']


def test_default_rule_has_no_429(server, connect):
    """Different endpoints of one rule would overrun the counter if they had separate limiters"""
    client = connect(app_with('mixed').new_client('main'))
    paths = ['posts/user/someone', 'profile', 'notifications', f'posts/{uuid4()}']

    assert [s for i in range(16) for s in get(client, paths[i % 4])] == [200] * 16
    assert server.count(429) <= 1


def test_two_rules_with_same_limit_are_separate(server, connect):
    """users/* and notifications/count have the same limit but different counters - different groups in GROUPS"""
    client = connect(app_with('two').new_client('main'))

    assert [s for i in range(12) for s in get(client, ['users/someone', 'notifications/count'][i % 2])] == [200] * 12
    assert set(client.limiters._limiters) == {'users anon', 'notifications-meta anon'}
    assert server.count(429) == 0


def test_path_not_in_table_grouped_by_limit(server, connect):
    """Endpoint missing in GROUPS is still limited: by the limit value, like in 2.x"""
    client = connect(app_with('fallback').new_client('main'))
    limiters = client.limiters

    assert limiters.key(limiters.template('get', 'other/first'), False) is None  # nothing known before the first response
    get(client, 'other/first')

    assert limiters.key(limiters.template('get', 'other/second'), False) == 'limit:7 anon'  # same shape - same limit
    assert list(limiters._limiters) == ['limit:7 anon']


def test_warns_when_group_limits_differ(server, connect, caplog):
    """Paths of one group with different limits mean the server rules changed and GROUPS is outdated"""
    client = connect(app_with('outdated').new_client('main'))

    with caplog.at_level('WARNING', logger='itd.limiter'):
        get(client, 'v1/auth/sessions')
        get(client, 'v1/auth/captcha/provider')

    assert any('server rules changed' in r.getMessage() for r in caplog.records)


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


def test_any_user_is_in_users_group(server, connect):
    """Crawling many users must be limited from the first request of each new user"""
    limiters = connect(app_with('crawl').new_client('main')).limiters

    assert limiters.key(limiters.template('get', 'users/anyone'), False) == 'users anon'
    assert limiters.key(limiters.template('get', f'posts/{uuid4()}'), True) == 'default auth'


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
    assert list(app.limiters._limiters) == ['trending anon']
    # first requests go before any limit is known, so a couple of 429 is possible (not counted by server, retried inside)
    assert server.count(429) <= 4


def test_with_and_without_token_are_separate(server, connect):
    app = app_with('auth')
    anon = connect(app.new_client('anon'))
    authed = connect(app.new_client('authed'))
    authed.authorize(access='eyAAAA.access')

    get(anon, 'hashtags/trending')
    get(authed, 'hashtags/trending')

    assert set(app.limiters._limiters) == {'trending anon', 'trending auth'}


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
    assert list(app.limiters._limiters) == ['trending anon']


def test_write_groups_from_table():
    from itd.limiter import Limiters

    assert Limiters.group('POST posts/{id}/like') == Limiters.group('DELETE posts/{id}/like') == 'post-like'
    assert Limiters.group('POST users/someone/follow') == Limiters.group('DELETE users/{id}/follow') == 'follow'
    assert Limiters.group('PATCH comments/{id}') == Limiters.group('GET profile') == 'default'
    assert Limiters.group('POST users/follow-status') == 'default'


def test_hidden_comment_limit(server, connect):
    """Anti-spam of comments (5 per window with replies) has no headers: limiter knows it and waits instead of 429"""
    client = connect(app_with('spam').new_client('main'))
    post, comment = uuid4(), uuid4()

    statuses = []
    for i in range(8):
        path = f'posts/{post}/comments' if i % 2 else f'comments/{comment}/replies'
        statuses.append(client.send_request(Request('post', path)).status_code)

    assert statuses == [200] * 8
    assert server.count(429) == 0


def test_hidden_limit_429_does_not_block_group(server, connect):
    """429 of the anti-spam comes with remaining of the default rule - other requests of the rule must not wait for it"""
    client = connect(app_with('spam-group', limiter=RateLimiter).new_client('main'))
    client.limiters.config.retries = 0
    post = uuid4()

    for _ in range(5):  # fill the anti-spam behind the limiter's back
        server._spam_wait(f'POST /api/posts/{post}/comments', False)
    assert client._send(Request('post', f'comments/{uuid4()}/replies')).status_code == 429

    start = monotonic()
    assert get(client, 'profile') == [200]  # default rule, same as replies
    assert monotonic() - start < 0.5
    assert client.limiters.delay('post', f'posts/{post}/comments', False) > 0  # but comments wait


def test_unknown_limit_blocks_only_its_requests(server, connect):
    client = connect(app_with('unknown', retries=0).new_client('main'))

    assert client._send(Request('post', 'other/spam')).status_code == 200
    assert client._send(Request('post', 'other/spam')).status_code == 429

    assert client.limiters.delay('post', 'other/spam', False) > 0
    assert client.limiters.delay('get', 'other/first', False) == 0


def test_retry_after_inside_error(server, connect):
    from itd.exceptions import retry_after
    from itd.request import Response

    response = Response(Request('post', 'x'), 429, json={'error': {'code': 'RATE_LIMIT_EXCEEDED', 'retryAfter': 50}})
    assert retry_after(response) == 50


def test_action_limits_are_per_account():
    """Action limits count requests of one account: another client is not slowed down by them"""
    from itd.limiter import Limiters

    limiters = Limiters(LimiterConfig(limiter=RateLimiter, **FAST))
    template = limiters.template('post', f'posts/{uuid4()}/comments')
    for _ in range(5):
        limiters.acquire(None, template, 'first')

    assert limiters.delay('post', f'posts/{uuid4()}/comments', True, account='first') > 0
    assert limiters.delay('post', f'comments/{uuid4()}/replies', True, account='first') > 0  # replies are comments too
    assert limiters.delay('post', f'posts/{uuid4()}/comments', True, account='second') == 0
    assert limiters.delay('post', f'posts/{uuid4()}/like', True, account='first') == 0  # other action


def test_action_hour_limit():
    """Hour limit holds after the minute one is free again; waits longer than max_retry_after raise even with block"""
    from itd.limiter import ActionLimiter

    limiter = ActionLimiter(LimiterConfig(max_retry_after=0.5, clock_margin=0.05), [(0.2, 2), (2, 3)])
    start = monotonic()
    for _ in range(3):
        limiter.acquire()
    assert 0.1 < monotonic() - start < 0.5  # third request waited for the minute window

    with pytest.raises(LocalRateLimitError) as error:
        limiter.acquire()
    assert 1.5 < error.value.retry_after <= 2.05  # hour window: from the first request
    assert monotonic() - start < 0.6  # not slept


def test_action_limits_in_table():
    from itd.limiter import Limiters

    limiters = Limiters(LimiterConfig(limiter=RateLimiter))
    like = limiters._action_for('POST posts/{id}/like', 'a')
    assert like is limiters._action_for('POST comments/{id}/like', 'a')  # likes of posts and comments together
    assert like.limits == [(60, 30), (3600, 200)]
    assert limiters._action_for('DELETE posts/{id}/like', 'a') is None  # unlike is not counted
    assert limiters._action_for('POST users/someone/follow', 'a').limits == [(60, 5), (3600, 20)]
    assert limiters._action_for('POST posts', 'a') is not limiters._action_for('POST posts/{id}/repost', 'a')
    assert Limiters()._action_for('POST posts', 'a') is None  # limiter is off
