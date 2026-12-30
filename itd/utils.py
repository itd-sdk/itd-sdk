from typing import Callable, TypeVar
from uuid import UUID


def mask_text(data: str) -> str:
    if data.startswith('ey'):
        if len(data) < 10:
            return '...'
        return data[2:6] + '...' + data[-4:]
    if len(data) < 7:
        return '...'
    return data[:3] + '...' + data[-3:]


T = TypeVar('T')


def nullable(fn: Callable[[T], T], value: T | None) -> T | None:
    if value is None:
        return None
    return fn(value)


ID = str | UUID
