from json import dumps
from pathlib import Path
from typing import Self

from filelock import FileLock
from platformdirs import user_data_path
from pydantist import DantistModel

from itd.client import Client
from itd.logger import get_logger

l = get_logger('app')
USER_DATA_PATH = user_data_path('itd_sdk', ensure_exists=True)


class AppData(DantistModel):
    clients: list[str] = []
    current_client: str | None = None

    def save(self, path: Path):
        path.write_text(dumps(self.to_dict()))

    @classmethod
    def load(cls, path: Path) -> Self:
        try:
            return cls.from_json(path.read_text())
        except ValueError:
            l.warning('corrupted file: %s', path.name)
            return cls()


class App:
    def __init__(self, name: str):
        self.name = name
        self.data = AppData.load(self.file)
        self._lock = FileLock(self.file.with_suffix('.lock'), timeout=60)
        self._clients: dict[str, Client] = {}

    def _get_client(self, name: str) -> Client:
        if name not in self._clients:
            self._clients[name] = Client(name, app=self)
        return self._clients[name]

    @property
    def file(self) -> Path:
        file = USER_DATA_PATH / 'v3' / 'apps' / f'{self.name}.json'
        if not file.exists():
            file.parent.mkdir(exist_ok=True, parents=True)
            file.write_text('{}')
        return file

    def new_client(self, name: str) -> Client:
        with self._lock:
            self.data = AppData.load(self.file)

            if name not in self.data.clients:
                self.data.clients.append(name)
                self.data.save(self.file)

        return self._get_client(name)

    def set_current_client(self, client: str | Client) -> None:
        with self._lock:
            self.data = AppData.load(self.file)

            if isinstance(client, str):
                c = client
            else:
                c = client.name

            if c not in self.data.clients:
                raise ValueError('client not found')

            self.data.current_client = c
            self.data.save(self.file)

    @property
    def current_client(self) -> Client | None:
        if self.data.current_client:
            return self._get_client(self.data.current_client)

    @property
    def clients(self) -> list[Client]:
        return [self._get_client(client) for client in self.data.clients]
