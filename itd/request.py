from collections.abc import Mapping
from dataclasses import dataclass, field
from json import JSONDecodeError
from typing import Any, Literal, cast
from uuid import uuid4

from requests import Session

from itd.exceptions import ITDException, check_for_errors
from itd.logger import get_logger
from itd.utils import mask_text

l = get_logger('request')
Method = Literal['get', 'post', 'put', 'patch', 'delete', 'sse', 'websocket']


@dataclass
class Request:
    method: Method
    path: str
    params: dict[str, Any] = field(default_factory=dict)
    # files: list[bytes] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    template: str | None = None  # path with placeholders (users/{username}) - rate limiter groups requests by it

    def send(self, session: Session) -> 'Response':
        return send_request(session, self)


@dataclass
class Response:
    request: Request
    status_code: int
    text: str | None = None
    json: dict[str, Any] | None = None
    cookies: dict[str, str | None] | None = None
    headers: Mapping[str, str] = field(default_factory=dict)  # case-insensitive (requests CaseInsensitiveDict)

    def check_for_errors(self, exceptions: tuple[type[ITDException]] | None = None) -> 'Response':
        check_for_errors(self, exceptions)
        return self


def init_api_session() -> Session:
    session = Session()
    session.headers.update(
        {
            'Accept-Language': 'ru-RU,ru;q=1',
            'Accept': 'application/json',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:140.0) Gecko/20100101 Firefox/140.0'
        }
    )
    return session


def send_request(session: Session, request: Request) -> Response:
    params = ' '.join([f'{k}={v}' for k, v in request.params.items()])
    if params:
        l.info('> %s [cyan]%s[/] - %s', request.method, request.path, params)
    else:
        l.info('> %s [cyan]%s[/] - [dim italic]empty[/]', request.method, request.path)

    request.headers['idempotency-key'] = str(uuid4())
    if request.method == 'get':
        res = session.get(f'https://xn--d1ah4a.com/api/{request.path}', params=request.params, headers=request.headers)
    else:
        res = session.request(request.method, f'https://xn--d1ah4a.com/api/{request.path}', json=request.params, headers=request.headers)

    try:
        json = res.json()
    except JSONDecodeError:
        json = None

    if res.status_code >= 500:
        level = 40
        color = 'dim red blink'
    elif res.status_code >= 400:
        level = 40
        color = 'red'
    elif res.status_code >= 300:
        level = 30
        color = 'yellow'
    else:
        level = 10
        color = 'blue'

    l.log(level, f'< [{color}]%s[/] {"%s" if json else "[green]%s[/]"}', res.status_code, json or f'\n"""\n{res.text}\n"""')

    return Response(request, res.status_code, res.text, json, res.cookies.get_dict(), res.headers)  # todo/verify: do not store text if json parsed scsfully


def check_access_token(access: str) -> bool:
    l.info('check access token %s', mask_text(access))
    res = init_api_session().get('https://xn--d1ah4a.com/api/users/me', headers={'Authorization': f'Bearer {access}'})
    l.info(f'check access token result [{"green" if res.status_code == 200 else "red"}]{res.status_code}[/]')
    return res.status_code == 200


def check_refresh_token(refresh: str) -> tuple[str, str] | None:
    l.info('check refresh token %s', mask_text(refresh))
    res = init_api_session().get('https://xn--d1ah4a.com/api/v1/auth/refresh', cookies={'refresh_token': refresh})
    l.info(f'check refresh token result [{"green" if res.status_code == 200 else "red"}]{res.status_code}[/]')
    if res.cookies.get('refresh_token') is None:
        return None
    return cast(str, res.json()['accessToken']), cast(str, res.cookies['refresh_token'])
