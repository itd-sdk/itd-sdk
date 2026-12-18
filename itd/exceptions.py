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


def check_for_errors(response: 'Response', exceptions: tuple[type[ITDException]] | None = None):
    for exc in (exceptions or ()) + BASE_AUTH_ERRORS:
        if exc.scode == response.status_code:
            raise exc

        if isinstance(response.json, dict):
            if isinstance(response.json.get('error'), dict):
                if (exc.jecode and exc.jecode.upper() == response.json['error'].get('code')) or (
                    exc.jemessage and exc.jemessage == response.json['error'].get('message')
                ):
                    raise exc

            if exc.jerror and exc.jerror == response.json.get('error'):
                raise exc

            if exc.check and exc.check(response):
                raise exc


BASE_AUTH_ERRORS = (AccessExpiredError, AccessInvalidError, RefreshInvalidError, UnauthorizedError)
