"""YAML site definitions -> validated dataclasses.

Errors carry the offending key path so a bad config says exactly which line to fix.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import yaml


class ConfigError(ValueError):
    """Raised with a dotted key path pointing at the offending config entry."""


# Actions the browser tier knows how to execute. `type_human` is the default for
# text entry; plain `type` exists as an escape hatch when a site's JS chokes on
# slow per-character input.
ACTIONS = frozenset(
    {
        "goto",
        "wait_for",
        "wait_for_any",
        "type",
        "type_human",
        "click",
        "press",
        "scroll",
        "sleep",
    }
)

_REQUIRED_BY_ACTION: dict[str, tuple[str, ...]] = {
    "goto": ("url",),
    "wait_for": ("selector",),
    "wait_for_any": ("selectors",),
    "type": ("selector", "value"),
    "type_human": ("selector", "value"),
    "click": ("selector",),
    "press": ("key",),
    "scroll": (),
    "sleep": (),
}


# Keys the `press` action understands -> their selenium `Keys` attribute. Here so
# that a typo is a config error rather than a fetch one.
KEYS = {
    "RETURN": "RETURN",
    "ENTER": "ENTER",
    "TAB": "TAB",
    "ESCAPE": "ESCAPE",
    "ESC": "ESCAPE",
    "SPACE": "SPACE",
    "BACKSPACE": "BACKSPACE",
    "ARROW_DOWN": "ARROW_DOWN",
    "ARROW_UP": "ARROW_UP",
    "PAGE_DOWN": "PAGE_DOWN",
    "PAGE_UP": "PAGE_UP",
}


SELECT_MODES = frozenset({"best", "first"})

ROLES = frozenset({"title", "author", "url", "annotation"})
REQUIRED_ROLES = ("title", "author", "url")

DEFAULT_IMPERSONATE = "chrome"
# Seconds the webdriver stays detached during a UC-mode page load.
DEFAULT_RECONNECT_TIME = 4.0


@dataclass(frozen=True)
class FieldSpec:
    """How to pull one value out of a page.

    Exactly one addressing mode is used: `selector` (a CSS path) or `label` (a
    lookup in the enclosing block's `labels` table). The label form exists because
    some values are only identifiable by the caption next to them - Yakaboo's
    characteristics rows are all `div.char`, distinguished solely by the text of
    their `.char__title` child.
    """

    selector: str | None = None
    attr: str | None = None
    optional: bool = False
    # Resolve a relative href/src against the site's base_url.
    absolute: bool = False
    # Collect every match as a list instead of taking the first.
    many: bool = False
    # Caption to look up in the enclosing block's `labels` table.
    label: str | None = None


@dataclass(frozen=True)
class ResultsSpec:
    item: str
    fields: dict[str, FieldSpec]


@dataclass(frozen=True)
class Marker:
    """A page-state probe: a selector, optionally qualified by exact text.

    The text predicate exists because some sites have no dedicated empty state.
    Yakaboo renders `<span class="category__amount">0 товарів</span>` - the same
    element reads "N товарів" when there are hits. Presence alone can't tell those
    apart and a substring test would match "10 товарів", so the comparison is
    against the element's fully normalized text.
    """

    selector: str
    text: str | None = None


@dataclass(frozen=True)
class LabelTableSpec:
    """A caption/value table, addressed generically.

    `item` selects one row, `label` the caption within it and `value` the payload.
    Keeping this in config rather than in code to stop the extractor from growing
    site-specific knowledge of markup like `.char__title`.
    """

    item: str
    label: str
    value: str


@dataclass(frozen=True)
class DetailSpec:
    """A second page, fetched for the one record that was matched.

    It carries its own `success_marker` because the search page's marker is by
    definition absent here, and detect.classify reads a configured-but-missing
    marker as a block.
    """

    fields: dict[str, FieldSpec]
    success_marker: Marker | None = None
    labels: LabelTableSpec | None = None


@dataclass(frozen=True)
class Step:
    action: str
    selector: str | None = None
    selectors: tuple[str, ...] = ()
    value: str | None = None
    url: str | None = None
    key: str | None = None
    seconds: float | None = None
    amount: int | None = None


@dataclass(frozen=True)
class HttpTier:
    url: str
    impersonate: str = DEFAULT_IMPERSONATE
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class BrowserTier:
    start_url: str
    steps: tuple[Step, ...] = ()
    reconnect_time: float = DEFAULT_RECONNECT_TIME
    solve_captcha: bool = False


@dataclass(frozen=True)
class ThrottleSpec:
    min_interval_seconds: float = 5.0
    jitter: float = 0.4


@dataclass(frozen=True)
class Roles:
    """Which declared field plays each part the code reads by name.

    Names are the site's own, from `results.fields` / `detail.fields`; a role says
    which key *is* the title, it does not rename anything. `annotation` is the
    site's own blurb, which a site may not have.
    """

    title: str
    author: str
    url: str
    annotation: str | None = None


@dataclass(frozen=True)
class SiteConfig:
    name: str
    base_url: str
    results: ResultsSpec
    roles: Roles
    # A second page, fetched for the matched record only. Optional: a site whose
    # search results already carry everything needs none.
    detail: DetailSpec | None = None
    http: HttpTier | None = None
    browser: BrowserTier | None = None
    success_marker: Marker | None = None
    empty_marker: Marker | None = None
    throttle: ThrottleSpec = field(default_factory=ThrottleSpec)
    respect_robots: bool = True
    wait_timeout: float = 15.0
    # "best" scores every result against the query; "first" trusts the site's own
    # relevance ranking and takes the top row. Prefer "first" when the site ranks
    # well and near-identical variants (editions, formats) would otherwise tie.
    select: str = "best"


def render(template: str, *, book: str, author: str = "") -> str:
    """Substitute {book}/{author}.

    Deliberately not str.format: site configs contain CSS selectors and URLs with
    literal braces, which format() would choke on.
    """
    return template.replace("{book}", book).replace("{author}", author).strip()


def render_url(template: str, *, book: str, author: str = "") -> str:
    """Same, but percent-encodes the values for use in a URL."""
    url = render(template, book=quote_plus(book), author=quote_plus(author))
    # An omitted author otherwise leaves a dangling separator, e.g. "?q=title+".
    return re.sub(r"(?:\+|%20)+$", "", url)


def _require(data: dict[str, Any], key: str, path: str) -> Any:
    if key not in data or data[key] is None:
        raise ConfigError(f"{path}.{key}: required key is missing")
    return data[key]


def _as_dict(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"{path}: expected a mapping, got {type(value).__name__}")
    return value


def _parse_field(name: str, raw: Any, path: str, *, labels: bool = False) -> FieldSpec:
    # Shorthand: `title: "h3"` means the same as `title: {selector: "h3"}`.
    if isinstance(raw, str):
        return FieldSpec(selector=raw)

    here = f"{path}.{name}"
    data = _as_dict(raw, here)
    selector = data.get("selector")
    label = data.get("label")
    many = bool(data.get("many", False))

    if selector and label:
        raise ConfigError(f"{here}: set either 'selector' or 'label', not both")
    if not selector and not label:
        raise ConfigError(f"{here}: required key is missing: 'selector' or 'label'")
    if label and not labels:
        raise ConfigError(f"{here}.label: needs a 'labels' table on the enclosing block")
    # A caption identifies exactly one row, so there is nothing for `many` to collect.
    if label and many:
        raise ConfigError(f"{here}: 'many' cannot be combined with 'label'")

    return FieldSpec(
        selector=None if selector is None else str(selector),
        attr=data.get("attr"),
        optional=bool(data.get("optional", False)),
        absolute=bool(data.get("absolute", False)),
        many=many,
        label=None if label is None else str(label),
    )


def _parse_marker(raw: Any, path: str) -> Marker | None:
    if raw is None:
        return None
    # Shorthand: `empty_marker: "p.no-results"` means presence alone is enough.
    if isinstance(raw, str):
        return Marker(selector=raw)
    data = _as_dict(raw, path)
    text = data.get("text")
    return Marker(
        selector=str(_require(data, "selector", path)),
        text=None if text is None else str(text),
    )


def _parse_results(raw: Any, path: str) -> ResultsSpec:
    data = _as_dict(raw, path)
    fields_raw = _as_dict(_require(data, "fields", path), f"{path}.fields")
    if not fields_raw:
        raise ConfigError(f"{path}.fields: define at least one field to extract")
    return ResultsSpec(
        item=str(_require(data, "item", path)),
        fields={
            name: _parse_field(name, spec, f"{path}.fields")
            for name, spec in fields_raw.items()
        },
    )


def _parse_labels(raw: Any, path: str) -> LabelTableSpec:
    data = _as_dict(raw, path)
    return LabelTableSpec(
        item=str(_require(data, "item", path)),
        label=str(_require(data, "label", path)),
        value=str(_require(data, "value", path)),
    )


def _parse_detail(raw: Any, path: str) -> DetailSpec:
    data = _as_dict(raw, path)
    labels_raw = data.get("labels")
    labels = None if labels_raw is None else _parse_labels(labels_raw, f"{path}.labels")

    fields_raw = _as_dict(_require(data, "fields", path), f"{path}.fields")
    if not fields_raw:
        raise ConfigError(f"{path}.fields: define at least one field to extract")

    return DetailSpec(
        fields={
            name: _parse_field(name, spec, f"{path}.fields", labels=labels is not None)
            for name, spec in fields_raw.items()
        },
        success_marker=_parse_marker(data.get("success_marker"), f"{path}.success_marker"),
        labels=labels,
    )


def _parse_roles(
    raw: Any, path: str, results: ResultsSpec, detail: DetailSpec | None
) -> Roles:
    data = _as_dict(raw, path)

    unknown = sorted(set(data) - ROLES)
    if unknown:
        allowed = ", ".join(sorted(ROLES))
        raise ConfigError(
            f"{path}: unknown role(s) {', '.join(unknown)} (allowed: {allowed})"
        )

    declared = set(results.fields) | set(detail.fields if detail else ())
    resolved: dict[str, str] = {}
    for role, value in data.items():
        if value is None:
            continue
        name = str(value)
        if name not in declared:
            raise ConfigError(
                f"{path}.{role}: {name!r} is not a field in results.fields or detail.fields"
            )
        resolved[role] = name

    for role in REQUIRED_ROLES:
        if role not in resolved:
            raise ConfigError(f"{path}.{role}: required key is missing")

    return Roles(**resolved)


def _parse_step(raw: Any, index: int, path: str) -> Step:
    here = f"{path}[{index}]"
    data = _as_dict(raw, here)
    action = str(_require(data, "action", here))
    if action not in ACTIONS:
        allowed = ", ".join(sorted(ACTIONS))
        raise ConfigError(f"{here}.action: unknown action {action!r} (allowed: {allowed})")

    for required in _REQUIRED_BY_ACTION[action]:
        if not data.get(required):
            raise ConfigError(f"{here}: action {action!r} requires {required!r}")

    if action == "press":
        key = str(data["key"]).strip().upper()
        if key not in KEYS:
            allowed = ", ".join(sorted(KEYS))
            raise ConfigError(f"{here}.key: unknown key {data['key']!r} (allowed: {allowed})")

    selectors = data.get("selectors") or ()
    if selectors and not isinstance(selectors, list):
        raise ConfigError(f"{here}.selectors: expected a list")

    return Step(
        action=action,
        selector=data.get("selector"),
        selectors=tuple(str(s) for s in selectors),
        value=data.get("value"),
        url=data.get("url"),
        key=data.get("key"),
        seconds=data.get("seconds"),
        amount=data.get("amount"),
    )


def parse_config(data: dict[str, Any]) -> SiteConfig:
    data = _as_dict(data, "<root>")

    http_raw = data.get("http")
    http = None
    if http_raw is not None:
        http_data = _as_dict(http_raw, "http")
        http = HttpTier(
            url=str(_require(http_data, "url", "http")),
            impersonate=str(http_data.get("impersonate", DEFAULT_IMPERSONATE)),
            headers=dict(http_data.get("headers") or {}),
        )

    browser_raw = data.get("browser")
    browser = None
    if browser_raw is not None:
        browser_data = _as_dict(browser_raw, "browser")
        steps_raw = browser_data.get("steps") or []
        if not isinstance(steps_raw, list):
            raise ConfigError("browser.steps: expected a list of steps")
        browser = BrowserTier(
            start_url=str(_require(browser_data, "start_url", "browser")),
            steps=tuple(
                _parse_step(step, i, "browser.steps")
                for i, step in enumerate(steps_raw)
            ),
            reconnect_time=float(browser_data.get("reconnect_time", DEFAULT_RECONNECT_TIME)),
            solve_captcha=bool(browser_data.get("solve_captcha", False)),
        )

    if http is None and browser is None:
        raise ConfigError("<root>: define at least one of 'http' or 'browser'")

    throttle_data = _as_dict(data.get("throttle") or {}, "throttle")
    throttle = ThrottleSpec(
        min_interval_seconds=float(throttle_data.get("min_interval_seconds", 5.0)),
        jitter=float(throttle_data.get("jitter", 0.4)),
    )

    select = str(data.get("select", "best"))
    if select not in SELECT_MODES:
        allowed = ", ".join(sorted(SELECT_MODES))
        raise ConfigError(f"<root>.select: unknown mode {select!r} (allowed: {allowed})")

    detail_raw = data.get("detail")
    results = _parse_results(_require(data, "results", "<root>"), "results")
    detail = None if detail_raw is None else _parse_detail(detail_raw, "detail")
    roles = _parse_roles(_require(data, "roles", "<root>"), "roles", results, detail)

    return SiteConfig(
        name=str(_require(data, "name", "<root>")),
        base_url=str(_require(data, "base_url", "<root>")),
        results=results,
        roles=roles,
        detail=detail,
        http=http,
        browser=browser,
        success_marker=_parse_marker(data.get("success_marker"), "success_marker"),
        empty_marker=_parse_marker(data.get("empty_marker"), "empty_marker"),
        throttle=throttle,
        respect_robots=bool(data.get("respect_robots", True)),
        wait_timeout=float(data.get("wait_timeout", 15.0)),
        select=select,
    )


def load_config(path: str | Path) -> SiteConfig:
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"config file not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML: {exc}") from exc
    if raw is None:
        raise ConfigError(f"{path}: file is empty")
    return parse_config(raw)


def resolve_config_path(site: str, config_dir: str | Path = "config") -> Path:
    return Path(config_dir) / f"{site}.yaml"
