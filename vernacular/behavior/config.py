"""vernacular.yml: a small, strict subset of YAML (scalars, lists and one level of mapping)."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from vernacular.behavior.expect import Expected, parse_expected


class ConfigError(ValueError):
    pass


def split_target(text: str) -> tuple[str, str]:
    module, _, function = text.partition(":")
    if not module or not function:
        raise ValueError(f"{text!r} must look like module:function, e.g. billing.tax:compute_total")
    return module, function


def amount(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except ArithmeticError:
        value = Decimal("NaN")
    if not value.is_finite() or value < 0:
        raise ValueError(f"{text!r} is not a number of 0 or more")
    return value


def seconds(text: str) -> float:
    value = float(text)
    if not 0 < value < float("inf"):
        raise ValueError(f"{text!r} is not a positive number of seconds")
    return value


def count(text: str) -> int:
    value = int(text)
    if value < 1:
        raise ValueError(f"{text!r} must be at least 1")
    return value


@dataclass
class Config:
    function: str
    corpus: str | None = None
    synthetic: str | None = None
    count: int = 10000
    options: dict[str, Any] = field(default_factory=dict)   # keyword arguments of behavior_diff
    base_dir: Path = Path(".")

    def corpus_path(self) -> Path | None:
        return self.base_dir / self.corpus if self.corpus else None


def _unquoted(text: str) -> Iterator[tuple[int, str]]:
    quote = None
    for i, char in enumerate(text):
        if quote:
            quote = None if char == quote else quote
        elif char in "\"'" and (i == 0 or text[i - 1] in " \t[{,:"):
            quote = char
        else:
            yield i, char
    if quote:
        raise ConfigError(f"unterminated quote in {text.strip()!r}")


def _without_comment(line: str) -> str:
    for i, char in _unquoted(line):
        if char == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i].rstrip()
    return line.rstrip()


def _split(text: str, separator: str, limit: int = -1) -> list[str]:
    cuts = [i for i, char in _unquoted(text) if char == separator][:limit if limit > 0 else None]
    return [text[a:b].strip() for a, b in zip([0, *(i + 1 for i in cuts)], [*cuts, len(text)])]


def _scalar(text: str) -> str:
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def _pair(text: str) -> tuple[str, str]:
    parts = _split(text, ":", 1)
    if len(parts) != 2 or not parts[0]:
        raise ConfigError(f"expected 'key: value', got {text!r}")
    return _scalar(parts[0]), parts[1]


def _mapping(pairs: list[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for key, value in map(_pair, pairs):
        if key in values:
            raise ConfigError(f"duplicate key {key!r}")
        values[key] = _scalar(value)
    return values


def _inline(text: str) -> str | list[str] | dict[str, str]:
    for opening, closing in ("[]", "{}"):
        if text.startswith(opening):
            if not text.endswith(closing):
                raise ConfigError(f"{text!r} does not end with {closing!r}")
            parts = [p for p in _split(text[1:-1], ",") if p]
            return _mapping(parts) if opening == "{" else [_scalar(p) for p in parts]
    return _scalar(text)


def _block(lines: list[str]) -> list[str] | dict[str, str]:
    if all(line.startswith("- ") for line in lines):
        return [_scalar(line[2:].strip()) for line in lines]
    return _mapping(lines)


def _parse(text: str) -> dict[str, Any]:
    entries: list[tuple[str, str, list[str]]] = []
    for number, line in enumerate(text.splitlines(), 1):
        try:
            line = _without_comment(line)
            if not line or (line == "---" and not entries):
                continue
            if line[0] not in " \t-":
                entries.append((*_pair(line), []))
            elif entries and not entries[-1][1]:
                entries[-1][2].append(line.strip())
            else:
                raise ConfigError(f"unexpected {line.strip()!r}")
        except ConfigError as e:
            raise ConfigError(f"line {number}: {e}") from None
    values: dict[str, Any] = {}
    for key, rest, block in entries:
        if key in values:
            raise ConfigError(f"duplicate key {key!r}")
        if not rest and not block:
            raise ConfigError(f"{key!r} has no value")
        values[key] = _inline(rest) if rest else _block(block)
    return values


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("must be a single value")
    return value


def _texts(value: Any) -> list[str]:
    if isinstance(value, dict):
        raise ValueError("must be a list")
    return [v.strip() for v in value.split(",") if v.strip()] if isinstance(value, str) else value


def _expectations(value: Any) -> dict[str, Expected]:
    if not isinstance(value, dict):
        raise ValueError("must map groups to changes, e.g. {CA: +0.50}")
    return {group: parse_expected(change) for group, change in value.items()}


def _target(value: Any) -> str:
    split_target(_text(value))
    return value


def _one(convert: Callable[[str], Any]) -> Callable[[Any], Any]:
    return lambda value: convert(_text(value))


SETTINGS = {"function": _target, "corpus": _text, "synthetic": _text, "count": _one(count)}
OPTIONS = {
    "seed": _one(int), "tolerance": _one(amount), "flag-delta": _one(amount),
    "expect-groups": _texts, "expect": _expectations, "path": _texts, "env": _texts,
    "replays": _one(int), "per-call-timeout": _one(seconds), "overall-timeout": _one(seconds),
    "base-function": _target,
}


def parse_config(text: str, base_dir: Path = Path(".")) -> Config:
    settings: dict[str, Any] = {}
    options: dict[str, Any] = {}
    for key, value in _parse(text).items():
        convert = SETTINGS.get(key) or OPTIONS.get(key)
        if not convert:
            raise ConfigError(f"unknown key {key!r} (allowed: {', '.join(sorted(SETTINGS | OPTIONS))})")
        try:
            (settings if key in SETTINGS else options)[key.replace("-", "_")] = convert(value)
        except ValueError as e:
            raise ConfigError(f"{key}: {e}") from e
    if "function" not in settings:
        raise ConfigError("function is required, e.g. billing.tax:compute_total")
    if ("corpus" in settings) == ("synthetic" in settings):
        raise ConfigError("give exactly one of corpus: <path> or synthetic: orders")
    if settings.get("synthetic", "orders") != "orders":
        raise ConfigError(f"synthetic must be 'orders', got {settings['synthetic']!r}")
    return Config(**settings, options=options, base_dir=base_dir)


def load_config(path: str | Path) -> Config:
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"cannot read config {p}: {e}") from e
    return parse_config(text, base_dir=p.resolve().parent)
