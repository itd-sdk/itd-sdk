from __future__ import annotations

from abc import abstractmethod
from typing import TYPE_CHECKING, Self

from pydantist import Config, DantistModel
from pydantist.alias_factories import to_camel

from itd.utils import ID

if TYPE_CHECKING:
    from itd.client import Client


class BaseModel(DantistModel, config=Config(alias_factory=to_camel)):
    client: object

    @classmethod
    def _f(cls, client: 'Client', data: dict) -> Self:
        return cls.from_dict(data | {'client': client})


class BaseRef:
    def __init__(self, client: 'Client', id: ID):
        self.client = client
        self.id = id

    @abstractmethod
    def get(self) -> BaseModel: ...


class BaseAPI:
    def __init__(self, client: 'Client'):
        self.client = client

    @abstractmethod
    def ref(self, id: ID) -> BaseRef: ...

    @abstractmethod
    def get(self, id: ID) -> BaseModel: ...

    def __call__(self, id: ID):
        return self.get(id)
