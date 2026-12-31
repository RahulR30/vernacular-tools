from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

KEYS = {"function", "corpus", "synthetic", "count", "seed",
        "expect-groups", "flag-delta", "tolerance"}


class ConfigError(ValueError):
    pass


@dataclass
class Config:
    function: str
    corpus: str | None = None
    synthetic: str | None = None
    count: int = 10000
    seed: int = 0
    expect_groups: list[str] = field(default_factory=list)
    flag_delta: Decimal | None = None
    tolerance: Decimal = Decimal("0")
    base_dir: Path = Path(".")

    @property
    def module(self) -> str:
        return self.function.partition(":")[0]

    @property
    def func(self) -> str:
        return self.function.partition(":")[2]

    def corpus_path(self) -> Path | None:
        if not self.corpus:
            return None
        p = Path(self.corpus)
        return p if p.is_absolute() else self.base_dir / p


def _scalar(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    return raw


def parse_config(text: str, base_dir: Path = Path(".")) -> Config:
    values: dict[str, object] = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if line[:1] in " \t":
            raise ConfigError(f"line {i}: unexpected indentation: {stripped!r}")
        key, sep, rest = stripped.partition(":")
        key, rest = key.strip(), rest.strip()
        if not sep:
            raise ConfigError(f"line {i}: expected 'key: value', got {stripped!r}")
        if key not in KEYS:
            raise ConfigError(f"line {i}: unknown key {key!r} "
                              f"(allowed: {', '.join(sorted(KEYS))})")
        if key in values:
            raise ConfigError(f"line {i}: duplicate key {key!r}")
        if rest.startswith("["):
            if not rest.endswith("]"):
                raise ConfigError(f"line {i}: unterminated list for {key!r}")
            values[key] = [_scalar(x) for x in rest[1:-1].split(",") if x.strip()]
        elif rest:
            values[key] = _scalar(rest.split(" #")[0])
        else:
            items = []
            while i < len(lines) and lines[i].strip().startswith("- "):
                items.append(_scalar(lines[i].strip()[2:]))
                i += 1
            if not items:
                raise ConfigError(f"line {i}: {key!r} has no value")
            values[key] = items
    return _build(values, base_dir)


def _build(v: dict, base_dir: Path) -> Config:
    fn = v.get("function")
    if not isinstance(fn, str) or ":" not in fn or not all(fn.partition(":")[::2]):
        raise ConfigError("function is required, as module:function "
                          "(e.g. billing.tax:compute_total)")
    corpus, synthetic = v.get("corpus"), v.get("synthetic")
    if bool(corpus) == bool(synthetic):
        raise ConfigError("give exactly one of corpus: <path> or synthetic: orders")
    if synthetic and synthetic != "orders":
        raise ConfigError(f"synthetic must be 'orders', got {synthetic!r}")
    groups = v.get("expect-groups", [])
    if isinstance(groups, str):
        groups = [g.strip() for g in groups.split(",") if g.strip()]
    try:
        cfg = Config(
            function=fn, corpus=corpus, synthetic=synthetic,
            count=int(v.get("count", 10000)), seed=int(v.get("seed", 0)),
            expect_groups=list(groups),
            flag_delta=Decimal(str(v["flag-delta"])) if "flag-delta" in v else None,
            tolerance=Decimal(str(v.get("tolerance", "0"))),
            base_dir=base_dir)
    except (ValueError, InvalidOperation) as e:
        raise ConfigError(f"bad numeric value: {e}") from e
    if cfg.count < 1:
        raise ConfigError("count must be at least 1")
    if not all(x.is_finite() and x >= 0 for x in (cfg.flag_delta, cfg.tolerance)
               if x is not None):
        raise ConfigError("flag-delta and tolerance must be finite and >= 0")
    return cfg


def load_config(path: str | Path) -> Config:
    p = Path(path)
    try:
        text = p.read_text()
    except OSError as e:
        raise ConfigError(f"cannot read config {p}: {e}") from e
    return parse_config(text, base_dir=p.resolve().parent)
