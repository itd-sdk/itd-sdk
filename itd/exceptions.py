from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from itd.request import Response


class ITDException(Exception):
    jecode: str | None = None  # ['error']['code'] # json_error_status_code
    jemessage: str | None = None  # ['error']['message'] # json_error_message
    jerror: str | None = None  # ['error'] (str) # json_message
    scode: int | None = None  # response status code
    check: Callable[['Response'], bool] | None = None
    text: str

    def __str__(self) -> str:
        return self.text

    @classmethod
    def from_response(cls, response: 'Response') -> 'ITDException':
        return cls()


class NotFoundError(ITDException):
    text = 'not found'
    scode = 404


class AuthError(ITDException): ...


class AccessError(AuthError): ...


class RefreshError(AuthError): ...


class AccessExpiredError(AccessError):
    text = 'access token expired'
    jerror = 'token expired'


class AccessInvalidError(AccessError, ValueError):
    text = 'invalid access token'
    jerror = 'Invalid token'


class RefreshInvalidError(RefreshError, ValueError):
    text = 'invalid refresh token'


class UnauthorizedError(AuthError):
    text = 'auth data required to perform this request'
    jecode = 'unauthorized'


class RateLimitError(ITDException):
    text = 'rate limit exceeded'
    scode = 429

    def __init__(self, retry_after: float = 0, scope: str | None = None):
        self.retry_after = retry_after
        self.scope = scope

    @classmethod
    def from_response(cls, response: 'Response') -> 'RateLimitError':
        scope = response.json.get('scope') if isinstance(response.json, dict) else None
        return cls(retry_after(response), scope or response.headers.get('x-ratelimit-scope'))

    def __str__(self) -> str:
        return f'{self.text}, retry after {self.retry_after}s' + (f' (scope {self.scope})' if self.scope else '')


class LocalRateLimitError(RateLimitError):
    text = 'request would exceed rate limit'  # raised by limiter before sending (LimiterConfig.block=False)


def retry_after(response: 'Response') -> float:
    """Seconds to wait after 429: retryAfter from the body or Retry-After header

    Rate limit rules put retryAfter on the top level, anti-spam limits (comments) - inside error
    """
    json = response.json if isinstance(response.json, dict) else {}
    error = json.get('error') if isinstance(json.get('error'), dict) else {}
    value = json.get('retryAfter', error.get('retryAfter'))
    if value is None:
        value = response.headers.get('retry-after')
    try:
        return float(value) if value is not None else 0
    except ValueError:
        return 0


def check_for_errors(response: 'Response', exceptions: tuple[type[ITDException]] | None = None):
    for exc in (exceptions or ()) + BASE_ERRORS:
        if exc.scode == response.status_code:
            raise exc.from_response(response)

        if isinstance(response.json, dict):
            if isinstance(response.json.get('error'), dict):
                if (exc.jecode and exc.jecode.upper() == response.json['error'].get('code')) or (
                    exc.jemessage and exc.jemessage == response.json['error'].get('message')
                ):
                    raise exc.from_response(response)

            if exc.jerror and exc.jerror == response.json.get('error'):
                raise exc.from_response(response)

            if exc.check and exc.check(response):
                raise exc.from_response(response)


BASE_AUTH_ERRORS = (AccessExpiredError, AccessInvalidError, RefreshInvalidError, UnauthorizedError)
BASE_ERRORS = BASE_AUTH_ERRORS + (RateLimitError,)
