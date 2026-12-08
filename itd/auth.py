from datetime import datetime
from json import dumps, loads
from pathlib import Path
from typing import TYPE_CHECKING

from platformdirs import user_data_path

from itd.logger import get_logger
from itd.request import Response
from itd.utils import mask_text, nullable

if TYPE_CHECKING:
    from itd.client import Client

l = get_logger('auth')
USER_DATA_PATH = user_data_path('itd_sdk', ensure_exists=True)


class AuthHandler:
    client: 'Client'
    updated_at: datetime | None = None

    access: str | None = None
    refresh: str | None = None

    def __init__(self, client: 'Client'):
        self.client = client

    def update_from_response(self, response: Response):
        if response.cookies and response.cookies.get('refresh_token'):
            self.refresh = response.cookies['refresh_token']
            l.debug('new refresh: %s (update from response)', nullable(mask_text, self.refresh))

        if response.json and response.json.get('accessToken'):
            self.access = response.json['accessToken']
            l.debug('new access: %s (update from response)', nullable(mask_text, self.access))

        self.updated_at = datetime.now()
        self.sync_with_file()

    def sync_with_file(self):
        file = loads(self.file.read_text())
        if file.get('updated_at'):
            file['updated_at'] = datetime.fromisoformat(file['updated_at'])

        write = self.updated_at and (file.get('updated_at') is None or self.updated_at > file['updated_at'])
        create = self.updated_at is None and file.get('updated_at') is None
        l.debug(
            f'sync with file - ours %s \\ theirs %s - [i]{"[green]write" if write else "[cyan]create" if create else "[yellow]read"}[/]',
            self.updated_at.strftime('%m.%d %H:%M:%S') if self.updated_at else None,
            file['updated_at'].strftime('%m.%d %H:%M:%S') if file.get('updated_at') else None
        )

        if write:
            l.debug('[green]write[/] to file access=%s refresh=%s', nullable(mask_text, self.access), nullable(mask_text, self.refresh))
            self.file.write_text(dumps({'access': self.access, 'refresh': self.refresh, 'updated_at': self.updated_at.isoformat()}))
        elif create:
            self.updated_at = datetime.now()
            self.file.write_text(dumps({'access': None, 'refresh': None, 'updated_at': self.updated_at.isoformat()}))
        else:
            l.debug('[yellow]read[/] from file access=%s refresh=%s', nullable(mask_text, file.get('access')), nullable(mask_text, file.get('refresh')))
            self.access = file['access']  # todo: pydantistize
            self.refresh = file['refresh']
            self.updated_at = file['updated_at']

    @property
    def file(self) -> Path:
        file = USER_DATA_PATH / 'v3' / 'clients' / f'{self.client.name}.json'
        if not file.exists():
            (USER_DATA_PATH / 'v3').mkdir(exist_ok=True)
            (USER_DATA_PATH / 'v3' / 'clients').mkdir(exist_ok=True)
            file.write_text('{}')
        return file

    def authorize(self, *, access: str | None = None, refresh: str | None = None):
        if access:
            self.access = access
            l.debug('new access: %s (explicit)', mask_text(self.access))
        if refresh:
            self.refresh = refresh
            l.debug('new refresh: %s (explicit)', mask_text(self.refresh))
        if access or refresh:
            self.updated_at = datetime.now()
