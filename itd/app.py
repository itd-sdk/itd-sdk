from dataclasses import dataclass, field
from json import dumps
from pathlib import Path
from threading import Lock
from typing import Self

from filelock import FileLock, Timeout
from platformdirs import user_data_path
from pydantist import DantistModel

from itd.client import Client
from itd.limiter import LimiterConfig, Limiters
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


@dataclass
class AppConfig:
    """Settings shared by every client of the app"""

    limiter: LimiterConfig = field(default_factory=LimiterConfig)


app_lock = Lock()


class App:
    def __init__(self, name: str, config: AppConfig | None = None):
        self.name = name

        if not app_lock.acquire(blocking=False):
            raise RuntimeError('only one app instance allowed')

        self._run_lock = FileLock(self.file.with_suffix('.run.lock'), timeout=0)
        try:
            self._run_lock.acquire()
        except Timeout:
            raise RuntimeError(f'app {name} is already running') from None

        self.config = config or AppConfig()
        self.limiters = Limiters(self.config.limiter)  # limits are per IP - shared by all clients
        self.data = AppData.load(self.file)
        self._lock = FileLock(self.file.with_suffix('.lock'), timeout=60)
        self._clients: dict[str, Client] = {}
        self._claimed_clients: dict[str, FileLock] = {}

    def _get_client(self, name: str) -> Client:
        if name not in self._clients:
            self._clients[name] = Client(name, app=self)
        self._claim_client(name)
        return self._clients[name]

    def _claim_client(self, name: str) -> None:
        folder = USER_DATA_PATH / 'v3' / 'claimed-clients' / name
        folder.mkdir(parents=True, exist_ok=True)
        lock = FileLock(folder / f'{self.name}.lock', timeout=0, thread_local=False)
        lock.acquire()
        self._claimed_clients[name] = lock

        apps = []
        for file in folder.glob('*.lock'):
            if file.name != f'{self.name}.lock':
                try:
                    with FileLock(file, timeout=0):
                        pass
                except Timeout:
                    apps.append(file.name.removesuffix('.lock'))
        if apps:
            l.warning('client %s also used by other apps: %s', name, ', '.join(apps))

    @property
    def file(self) -> Path:
        file = USER_DATA_PATH / 'v3' / 'apps' / f'{self.name}.json'
        if not file.exists():
            file.parent.mkdir(exist_ok=True, parents=True)
            file.write_text('{}')
        return file

    def client(self, name: str) -> Client:
        try:
            return self.new_client(name)
        except ValueError:
            return self._get_client(name)

    def new_client(self, name: str) -> Client:
        if (USER_DATA_PATH / 'v3' / 'clients' / f'{name}.json').exists():
            raise ValueError('Client already exists')

        with self._lock:
            self.data = AppData.load(self.file)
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
