"""Pick the result that actually matches the requested book and author."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

from .config import Roles
from .parse import Record

_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)
_WHITESPACE = re.compile(r"\s+")
_LEADING_ARTICLE = re.compile(r"^(the|a|an)\s+")

# Author fields are frequently prefixed on real sites ("by Jane Austen").
_BY_PREFIX = re.compile(r"^\s*by\s+", re.IGNORECASE)

TITLE_WEIGHT = 0.7
AUTHOR_WEIGHT = 0.3

# Measured: a nonsense title with no author scored 0.603 against an unrelated book.
# A partial title match is caught by the containment rule in `similarity` and
# scores 0.9, so 0.75 sits in the gap.
DEFAULT_THRESHOLD = 0.75


@dataclass(frozen=True)
class Match:
    record: Record
    score: float


def normalize(value: object) -> str:
    if not value:
        return ""
    # A `many` field arrives as a list. Nothing scoreable is, so treat it as absent.
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKD", value)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = _BY_PREFIX.sub("", text.casefold())
    text = _PUNCT.sub(" ", text)
    text = _WHITESPACE.sub(" ", text).strip()
    return _LEADING_ARTICLE.sub("", text)


def similarity(left: str | None, right: str | None) -> float:
    a, b = normalize(left), normalize(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    # Containment is a strong signal that SequenceMatcher alone under-rates:
    # "pride and prejudice" inside "pride and prejudice and zombies".
    ratio = SequenceMatcher(None, a, b).ratio()
    if a in b or b in a:
        return max(ratio, 0.9)
    return ratio


def score_record(record: Record, book: str, author: str = "", *, roles: Roles) -> float:
    title_score = similarity(record.get(roles.title), book)
    if not author:
        return title_score
    author_score = similarity(record.get(roles.author), author)
    return TITLE_WEIGHT * title_score + AUTHOR_WEIGHT * author_score


def best_match(
    records: list[Record],
    book: str,
    author: str = "",
    threshold: float = DEFAULT_THRESHOLD,
    *,
    roles: Roles,
) -> Match | None:
    best: Match | None = None
    for record in records:
        value = score_record(record, book, author, roles=roles)
        # Strictly greater, so the site's own ordering breaks ties.
        if best is None or value > best.score:
            best = Match(record=record, score=value)
    if best is None or best.score < threshold:
        return None
    return best


def rank(
    records: list[Record], book: str, author: str = "", *, roles: Roles
) -> list[Match]:
    """All candidates, best first -- logged at DEBUG to explain a bad pick."""
    matches = [
        Match(record=record, score=score_record(record, book, author, roles=roles))
        for record in records
    ]
    return sorted(matches, key=lambda m: m.score, reverse=True)
