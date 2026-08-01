"""Turning a chat message into a list of books.

One book per line, `Title | Author`, the author optional. Everything a line can
get wrong is reported back rather than guessed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

SEPARATOR = "|"
COMMENT_PREFIX = "#"
MAX_LINE_CHARS = 300

# A leading `/lookup` or `/lookup@thebot`, with the rest of the line intact.
_COMMAND = re.compile(r"^/[A-Za-z0-9_]+(?:@[A-Za-z0-9_]+)?[ \t]*")


@dataclass(frozen=True)
class BookRequest:
    title: str
    author: str = ""

    def __str__(self) -> str:
        return f"{self.title} - {self.author}" if self.author else self.title


def parse_books(text: str) -> tuple[list[BookRequest], list[str]]:
    """Split a message into books and the lines that could not be used.

    Duplicates are dropped: the same title twice in one paste is a slip, and it
    would otherwise be scraped and researched twice.
    """
    books: list[BookRequest] = []
    rejected: list[str] = []
    seen: set[tuple[str, str]] = set()

    for line in _COMMAND.sub("", text or "", count=1).splitlines():
        line = line.strip()
        if not line or line.startswith(COMMENT_PREFIX):
            continue

        if len(line) > MAX_LINE_CHARS:
            rejected.append(f"{line[:60]}… (over {MAX_LINE_CHARS} characters)")
            continue

        title, _, author = line.partition(SEPARATOR)
        title, author = title.strip(), author.strip()
        if not title:
            rejected.append(f"{line} (no title)")
            continue

        key = (title.casefold(), author.casefold())
        if key in seen:
            continue
        seen.add(key)
        books.append(BookRequest(title=title, author=author))

    return books, rejected
