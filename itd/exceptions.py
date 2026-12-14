from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from itd.request import Response


class ITDException(Exception):
    ecode: str | None = None  # ['error']['code']
    emessage: str | None = None  # ['error']['message']
    scode: int | None = None  # response status code
    check_callback: Callable[['Response'], bool] | None = None
    text: str

    def __str__(self) -> str:
        return self.text


class AccessTokenInvalidError(ITDException, ValueError):
    text = 'invalid access token'


class RefreshTokenInvalidError(ITDException, ValueError):
    text = 'invalid refresh token'


class NotFoundError(ITDException):
    scode = 404
    text = 'not found'


def check_for_errors(response: 'Response', exceptions: tuple[ITDException]):
    for exc in exceptions:
        if exc.scode == response.status_code:
            raise exc

        if isinstance(response.json, dict):
            if isinstance(response.json.get('error'), dict):
                if exc.ecode == response.json['error'].get('code') or exc.emessage == response.json['error'].get('message'):
                    raise exc

            if exc.check_callback and exc.check_callback(response):
                raise exc
