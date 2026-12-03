"""Shared result ordering and pagination, independent of Telegram or providers."""
from dataclasses import dataclass
from typing import Callable, Generic, Iterable, TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class ResultPage(Generic[T]):
    items: tuple[tuple[int, T], ...]
    page: int
    pages: int
    total: int


def order_results(items: Iterable[T], *, include: Callable[[T], bool], key: Callable[[T], tuple]):
    """Keep immutable source indexes even when sorting or filtering."""
    indexed = [(index, item) for index, item in enumerate(items) if include(item)]
    return sorted(indexed, key=lambda pair: (*key(pair[1]), pair[0]))


def result_page(indexed, page: int, size: int):
    if type(size) is not int or size < 1:
        raise ValueError("Invalid page size")
    total = len(indexed)
    pages = max(1, (total + size - 1) // size)
    page = max(0, min(page, pages - 1))
    return ResultPage(tuple(indexed[page*size:(page+1)*size]), page, pages, total)
