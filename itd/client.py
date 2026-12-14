from itd.auth import AuthHandler
from itd.exceptions import AccessTokenInvalidError, RefreshTokenInvalidError
from itd.request import Request, Response, check_access_token, check_refresh_token, init_api_session


class Client:
    def __init__(self, name: str):
        self.name = name
        self.auth_handler = AuthHandler(self)
        self.auth_handler.sync()
        self.api_session = init_api_session()

    def _sync_tokens(self):
        self.api_session.cookies.set('refresh_token', self.auth_handler.data.refresh)
        if self.auth_handler.data.access:
            self.api_session.headers['Authorization'] = f'Bearer {self.auth_handler.data.access}'
        else:
            self.api_session.headers.pop('Authorization', None)

    def send_request(self, request: Request) -> Response:
        self.auth_handler.sync_if_changed()
        self._sync_tokens()
        res = request.send(self.api_session)
        self.auth_handler.update(res)
        self._sync_tokens()
        return res

    def authorize(self, *, access: str | None = None, refresh: str | None = None, check: bool = False):
        if check:
            if access:
                if not check_access_token(access):
                    raise AccessTokenInvalidError()
            if refresh:
                if not (tokens := check_refresh_token(refresh)):
                    raise RefreshTokenInvalidError()
                access, refresh = tokens

        self.auth_handler.authorize(access=access, refresh=refresh)
        self._sync_tokens()

    def update_access_token(self):
        prev = self.auth_handler.data.access
        with self.auth_handler._lock:
            # get from file (maybe someone else updated for us)
            self.auth_handler.sync()
            if self.auth_handler.data.access != prev:
                return self.auth_handler.data.access

            # update ourself
            res = self.send_request(Request('post', 'v1/auth/refresh'))
            return res.json.get('accessToken') if res.json else None
