"""The matched book, appended to a CSV file.

One row per successful lookup, header written once.
"""

from __future__ import annotations

import csv
import logging
from pathlib import Path

from .parse import Record

log = logging.getLogger(__name__)

# A downstream contract: this exact header, in this order, with these spellings
# (`slag` included). book_name_ua, slag, first_name_author, last_name_author,
# included_works and recommend have no producer and are always empty.
COLUMNS = (
    "main_book_name",
    "book_name_ua",
    "slag",
    "annotation",
    "annotation_source",
    "avtor_staryy",
    "first_name_author",
    "last_name_author",
    "UKR_publish_year",
    "first_publish_year",
    "cover",
    "original_language",
    "synonym",
    "series",
    "num_in_series",
    "cycle",
    "format",
    "included_works",
    "pages",
    "category",
    "recommend",
    "url",
)

# `many: true` fields arrive as lists. Semicolon rather than comma, so the value
# stays legible inside a cell of a comma-delimited file.
MULTI_VALUE_SEPARATOR = "; "

DEFAULT_FILENAME = "books.csv"


def default_path(data_dir: str | Path) -> Path:
    """Where results land unless the caller says otherwise.

    Under the data dir, so it follows `--data-dir` / `BOOKBOT_DATA_DIR`.
    """
    return Path(data_dir) / "results" / DEFAULT_FILENAME


# Leading characters a spreadsheet executes as a formula.
_FORMULA_PREFIXES = "=+-@\t\r"


def _guard_formula(text: str) -> str:
    if not text or text[0] not in _FORMULA_PREFIXES:
        return text
    try:
        float(text)  # a plain negative number is not a formula
    except ValueError:
        return "'" + text
    return text


def _flatten(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        text = MULTI_VALUE_SEPARATOR.join(str(item) for item in value if item)
    else:
        text = str(value)
    return _guard_formula(text)


def row_from(record: Record) -> dict[str, str]:
    """Project a merged record onto `COLUMNS`; a missing field is an empty cell."""
    return {column: _flatten(record.get(column)) for column in COLUMNS}


def append_row(record: Record, path: str | Path) -> Path:
    """Append one book, writing the header only when the file is created."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = row_from(record)

    write_header = not path.exists() or path.stat().st_size == 0

    with path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        if write_header:
            writer.writeheader()
        writer.writerow(row)

    log.debug("csv row written", extra={"path": str(path), "header": write_header, **row})
    return path
