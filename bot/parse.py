"""HTML -> records, via selectolax.

Both fetch tiers hand back an HTML string, so this runs unchanged whether the page
came from curl_cffi or from the browser's page_source.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import urljoin

from selectolax.parser import HTMLParser

from .config import DetailSpec, FieldSpec, LabelTableSpec, Marker, ResultsSpec

log = logging.getLogger(__name__)

_WHITESPACE = re.compile(r"\s+")

# A field is a single value, or a list of them when the spec says `many`.
Value = str | list[str] | None
Record = dict[str, Value]


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    collapsed = _WHITESPACE.sub(" ", value).strip()
    return collapsed or None


def _node_text(node) -> str | None:
    """A node's text, whitespace collapsed.

    Deliberately not `text(strip=True)`: that strips each text node before joining
    them, destroying the boundary between adjacent elements.
    """
    return _clean(node.text())


def selector_present(html: str, selector: str | None) -> bool:
    if not html or not selector:
        return False
    try:
        return HTMLParser(html).css_first(selector) is not None
    except Exception:
        # A malformed selector shouldn't crash a run mid-flight; the marker simply
        # doesn't match, and detect.py treats that as "content absent".
        log.warning("bad selector", extra={"selector": selector})
        return False


def marker_present(html: str, marker: "Marker | str | None") -> bool:
    """Whether a page-state marker matches.

    Without a `text` predicate this is plain presence. With one, every element
    matching the selector is checked for an exact normalized-text match - exact
    rather than substring, because "0 товарів" is a substring of "10 товарів".
    """
    if marker is None or not html:
        return False
    if isinstance(marker, str):
        return selector_present(html, marker)
    if marker.text is None:
        return selector_present(html, marker.selector)

    wanted = _WHITESPACE.sub(" ", marker.text).strip()
    try:
        nodes = HTMLParser(html).css(marker.selector)
    except Exception:
        log.warning("bad selector", extra={"selector": marker.selector})
        return False
    return any(_node_text(node) == wanted for node in nodes)


def _value_of(node, spec: FieldSpec, base_url: str) -> str | None:
    value = _clean(node.attributes.get(spec.attr)) if spec.attr else _node_text(node)
    if value and spec.absolute and base_url:
        return urljoin(base_url, value)
    return value


def _label_lookup(
    root, labels: LabelTableSpec, spec: FieldSpec, base_url: str
) -> str | None:
    """Find the row whose caption matches, and return its value.

    Exact, not substring: "Рік видання" would otherwise match "Рік першого видання".
    """
    wanted = _WHITESPACE.sub(" ", spec.label or "").strip()
    for row in root.css(labels.item):
        caption = row.css_first(labels.label)
        if caption is None or _node_text(caption) != wanted:
            continue
        target = row.css_first(labels.value)
        return _value_of(target, spec, base_url) if target is not None else None
    return None


def _extract_field(
    node, spec: FieldSpec, base_url: str = "", labels: LabelTableSpec | None = None
) -> Value:
    if spec.label is not None:
        return None if labels is None else _label_lookup(node, labels, spec, base_url)

    if spec.many:
        values = [
            value
            for match in node.css(spec.selector)
            if (value := _value_of(match, spec, base_url))
        ]
        # None rather than [] so `optional` and the missing-field warning behave
        # exactly as they do for single-valued fields.
        return values or None

    target = node.css_first(spec.selector)
    return _value_of(target, spec, base_url) if target is not None else None


def _extract_all(
    container,
    fields: dict[str, FieldSpec],
    base_url: str,
    labels: LabelTableSpec | None = None,
) -> tuple[Record, list[str]]:
    record: Record = {}
    missing: list[str] = []
    for name, spec in fields.items():
        value = _extract_field(container, spec, base_url, labels)
        if value is None and not spec.optional:
            missing.append(name)
        record[name] = value
    return record, missing


def extract_records(html: str, results: ResultsSpec, base_url: str = "") -> list[Record]:
    """Extract every `results.item` match into a dict of field -> value.

    A missing non-optional field yields None and a warning rather than an exception:
    one malformed row in a result list should not discard the whole page.
    """
    if not html:
        return []

    tree = HTMLParser(html)
    records: list[Record] = []

    for node in tree.css(results.item):
        record, missing = _extract_all(node, results.fields, base_url)
        if missing:
            log.warning(
                "record missing required fields",
                extra={"fields": missing, "item_selector": results.item},
            )
        records.append(record)

    return records


def extract_detail(html: str, detail: DetailSpec, base_url: str = "") -> Record:
    """Extract one record from a whole detail page.

    Identical field machinery to `extract_records`; the document itself is the
    container, because a detail page has no repeated item to iterate.
    """
    if not html:
        return {}

    record, missing = _extract_all(
        HTMLParser(html), detail.fields, base_url, detail.labels
    )
    if missing:
        log.warning("detail page missing required fields", extra={"fields": missing})
    return record
