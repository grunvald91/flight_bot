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

def compact_table_block(headers, rows, *, right=()):
    """Native Bot API table block, with plain text cells and required alignments."""
    def cell(value, column, header=False):
        result = {"text": str(value), "align": "right" if column in right else "center",
                  "valign": "middle"}
        if header:
            result["is_header"] = True
        return result
    headers = tuple(headers)
    cells = [[cell(value, column, True) for column, value in enumerate(headers)]]
    for row in rows:
        if len(row) != len(headers):
            raise ValueError("Invalid table row width")
        cells.append([cell(value, column) for column, value in enumerate(row)])
    return {"type": "table", "cells": cells, "is_compact": True, "is_striped": True}
