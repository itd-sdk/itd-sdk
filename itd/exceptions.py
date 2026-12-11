class ITDException(Exception):
    code: str | None = None  # ['error']['code']
    message: str | None = None  # ['error']['message']
    status_code: int | None = None  # response status code
    # res_check: Callable[[Response], bool] | None = None
    # text_check: Callable[[str], bool] | None = None
    # json_check: Callable[[dict], bool] | None = None
    text: str

    def __str__(self) -> str:
        return self.text


class AccessTokenInvalidError(ITDException, ValueError):
    text = 'Invalid access token'


class RefreshTokenInvalidError(ITDException, ValueError):
    text = 'Invalid refresh token'
