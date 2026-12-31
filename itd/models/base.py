from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Generic, Self, TypeVar

from pydantist import Config, DantistModel
from pydantist.alias_factories import to_camel

from itd.utils import ID

if TYPE_CHECKING:
    from itd.client import Client


class BaseModel(DantistModel, config=Config(alias_factory=to_camel)):
    if TYPE_CHECKING:
        client: Client

    @classmethod
    def from_api(cls, client: 'Client', data: dict) -> Self:
        instance = cls.from_dict(data)
        instance.client = client
        return instance


class BaseRef:
    def __init__(self, client: 'Client', id: ID):
        self.client = client
        self.id = id

    @abstractmethod
    def get(self) -> BaseModel: ...


M = TypeVar('M', bound=BaseModel)
R = TypeVar('R', bound=BaseRef)


class BaseAPI(ABC, Generic[M, R]):
    def __init__(self, client: 'Client'):
        self.client = client

    @abstractmethod
    def ref(self, id: ID) -> BaseRef: ...

    @abstractmethod
    def get(self, id: ID) -> BaseModel: ...

    def __call__(self, id: ID):
        return self.get(id)
