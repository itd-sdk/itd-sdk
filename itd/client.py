from itd.auth import AuthHandler
from itd.exceptions import AccessTokenInvalidError, RefreshTokenInvalidError
from itd.request import Request, Response, check_access_token, check_refresh_token, init_api_session, send_request


class Client:
    def __init__(self, name: str):
        self.name = name
        self.auth_handler = AuthHandler(self)
        self.auth_handler.sync_with_file()
        self.api_session = init_api_session()

    def _sync_with_auth_handler(self):
        self.api_session.cookies.set('refresh_token', self.auth_handler.refresh)
        self.api_session.headers['Authorization'] = f'Bearer {self.auth_handler.access}'

    def send_request(self, request: Request) -> Response:
        res = send_request(self.api_session, request)
        self.auth_handler.update_from_response(res)
        self._sync_with_auth_handler()
        return res

    def authorize(self, *, access: str | None = None, refresh: str | None = None, check: bool = False):
        if check:
            if access:
                if not check_access_token(access):
                    raise AccessTokenInvalidError()
            if refresh:
                if not (refresh := check_refresh_token(refresh)):
                    raise RefreshTokenInvalidError()

        self.auth_handler.authorize(access=access, refresh=refresh)
        self._sync_with_auth_handler()

    def update_access_token(self):
        res = self.send_request(Request('post', 'v1/auth/refresh'))
        return res.json.get('accessToken') if res.json else None
