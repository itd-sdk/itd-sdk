from datetime import datetime
from json import dumps
from pathlib import Path
from typing import TYPE_CHECKING

from filelock import FileLock
from platformdirs import user_data_path
from pydantist import DantistModel

from itd.logger import get_logger
from itd.request import Response
from itd.utils import mask_text, nullable

if TYPE_CHECKING:
    from itd.client import Client

l = get_logger('auth')
USER_DATA_PATH = user_data_path('itd_sdk', ensure_exists=True)


class AuthData(DantistModel):
    access: str | None = None
    refresh: str | None = None
    updated_at: datetime | None = None

    def save(self, path: Path):
        path.write_text(dumps(self.to_dict() | {'updated_at': self.updated_at.isoformat() if self.updated_at else None}))

    @classmethod
    def load(cls, path: Path):
        try:
            return cls.from_json(path.read_text())
        except ValueError:
            l.warning('corrupted file: %s', path.name)
            return cls()


class AuthHandler:
    client: 'Client'
    data: AuthData

    def __init__(self, client: 'Client'):
        self.client = client
        self.data = AuthData()
        self._mtime: int | None = None
        self._lock = FileLock(self.file.with_suffix('.lock'), timeout=60)

    def update(self, response: Response):
        changed = False
        if response.cookies and response.cookies.get('refresh_token'):
            changed = True
            self.data.refresh = response.cookies['refresh_token']
            l.debug('new refresh: %s (update from response)', nullable(mask_text, self.data.refresh))

        if response.json and response.json.get('accessToken'):
            changed = True
            self.data.access = response.json['accessToken']
            l.debug('new access: %s (update from response)', nullable(mask_text, self.data.access))

        if changed:
            self.data.updated_at = datetime.now()
            self.sync()

    def sync(self):
        with self._lock:
            file: AuthData = AuthData.load(self.file)

            l.debug(
                'sync with file - ours %s \\ theirs %s',
                self.data.updated_at.strftime('%m.%d %H:%M:%S') if self.data.updated_at else None,
                file.updated_at.strftime('%m.%d %H:%M:%S') if file.updated_at else None
            )

            if self.data.updated_at and (file.updated_at is None or (self.data.updated_at > file.updated_at)):
                l.debug('[green]write[/] to file access=%s refresh=%s', nullable(mask_text, self.data.access), nullable(mask_text, self.data.refresh))
                self.data.save(self.file)
            elif self.data.updated_at is None and file.updated_at is None:
                l.debug('[cyan]create[/] file')
                self.data.updated_at = datetime.now()
                self.data.save(self.file)
            elif self.data.updated_at == file.updated_at:
                l.debug('[dim]skip[/] syncing')
            else:
                l.debug('[yellow]read[/] from file access=%s refresh=%s', nullable(mask_text, file.access), nullable(mask_text, file.refresh))
                self.data = file
            self._mtime = self.file.stat().st_mtime_ns

    def sync_if_changed(self):
        mtime = self.file.stat().st_mtime_ns
        if mtime != self._mtime:
            l.debug('file changed')
            self._mtime = mtime
            self.sync()

    @property
    def file(self) -> Path:
        file = USER_DATA_PATH / 'v3' / 'clients' / f'{self.client.name}.json'
        if not file.exists():
            file.parent.mkdir(exist_ok=True, parents=True)
            file.write_text('{}')
        return file

    def authorize(self, *, access: str | None = None, refresh: str | None = None):
        if access:
            self.data.access = access
            l.debug('new access: %s (explicit)', mask_text(self.data.access))
        if refresh:
            self.data.refresh = refresh
            l.debug('new refresh: %s (explicit)', mask_text(self.data.refresh))
        if access or refresh:
            self.data.updated_at = datetime.now()
            with self._lock:
                self.sync()

    @property
    def can_autoupdate_access(self) -> bool:
        return self.data.refresh is not None
