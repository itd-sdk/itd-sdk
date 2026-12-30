from time import sleep
from typing import TYPE_CHECKING

from itd.auth import AuthHandler
from itd.exceptions import AccessError, AccessInvalidError, ITDException, RefreshInvalidError, retry_after
from itd.limiter import Limiters
from itd.logger import get_logger
from itd.models.user import UserAPI
from itd.request import Request, Response, check_access_token, check_refresh_token, init_api_session
from itd.utils import mask_text, nullable

if TYPE_CHECKING:
    from itd.app import App

l = get_logger('client')


class Client:
    def __init__(self, name: str, app: 'App | None' = None):
        self.app = app
        self.name = name
        self.auth_handler = AuthHandler(self)
        self.api_session = init_api_session()

        self.user = UserAPI(self)

    def _sync_tokens(self):
        self.api_session.cookies.set('refresh_token', self.auth_handler.data.refresh)
        if self.auth_handler.data.access:
            self.api_session.headers['Authorization'] = f'Bearer {self.auth_handler.data.access}'
        else:
            self.api_session.headers.pop('Authorization', None)

    @property
    def limiters(self) -> Limiters | None:
        return self.app.limiters if self.app else None

    def _send(self, request: Request) -> Response:
        """One request through the rate limiter, 429 is retried after retryAfter (429 is not counted by server)"""
        limiters = self.limiters
        if limiters:
            template = limiters.template(request.method, request.path, request.template)
            auth = 'Authorization' in self.api_session.headers
            for attempt in range(limiters.config.retries + 1):
                key = limiters.key(template, auth)
                number = limiters.acquire(key, template)
                res = request.send(self.api_session)
                limiters.update(template, auth, res, key, number)

                wait = retry_after(res)
                if res.status_code != 429 or attempt == limiters.config.retries or wait > limiters.config.max_retry_after:
                    return res
                l.warning('rate limit on %s, retry after %ss (%s/%s)', request.path, wait, attempt + 1, limiters.config.retries)
                if limiters.config.limiter is None:  # no limiter to wait in - wait here
                    sleep(wait)
            return res
        return request.send(self.api_session)

    def send_request(self, request: Request, exceptions: tuple[type[ITDException]] | None = None, *, autoupdate: bool = True) -> Response:
        def req() -> Response:
            res = self._send(request)
            self.auth_handler.update(res)
            self._sync_tokens()
            return res

        self.auth_handler.sync_if_changed()
        self._sync_tokens()
        res = req()

        try:
            res.check_for_errors(exceptions)  # todo: raise exc for unknown errors

        except AccessError:
            if autoupdate and self.auth_handler.can_autoupdate_access:
                l.debug('autoupdate access %s -> %s', nullable(mask_text, self.auth_handler.data.access), nullable(mask_text, self.update_access_token()))
                return req().check_for_errors(exceptions)
            l.error('unable to autoupdate access')
            raise

        return res

    def authorize(self, *, access: str | None = None, refresh: str | None = None, check: bool = False):
        if check:
            if access:
                if not check_access_token(access):
                    raise AccessInvalidError()
            if refresh:
                if not (tokens := check_refresh_token(refresh)):
                    raise RefreshInvalidError()
                access, refresh = tokens

        self.auth_handler.authorize(access=access, refresh=refresh)
        self._sync_tokens()

    def update_access_token(self) -> str | None:
        prev = self.auth_handler.data.access
        with self.auth_handler._lock:
            # get from file (maybe someone else updated for us)
            self.auth_handler.sync()
            if self.auth_handler.data.access != prev:
                self._sync_tokens()  # manual update sync tokens, while just fetch from file does not
                return self.auth_handler.data.access

            # update ourselfs
            res = self.send_request(Request('post', 'v1/auth/refresh'), autoupdate=False)
            return res.json.get('accessToken') if res.json else None

    def make_current(self):
        assert self.app
        self.app.set_current_client(self)
