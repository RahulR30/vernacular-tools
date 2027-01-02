"""Subprocess runner: import one function from one checkout, replay a corpus.

Reads a JSON job on stdin, writes {"results", "files", "lines"} or {"fatal": msg} on stdout.
files are the checkout's loaded modules; lines are the (line, inside a function) pairs the traced ones executed.
Each result is {status: ok|raise|timeout, value|error, error_type?, args?, printed?};
args is present only when the call mutated its inputs.

Runs standalone (no vernacular imports) so the target checkout owns sys.path.
Isolation, not a security sandbox: same trust level as running the repo's tests.
"""
import contextlib
import copyreg
import dataclasses
import datetime
import decimal
import enum
import fractions
import functools
import importlib
import inspect
import io
import json
import os
import random
import signal
import sys
import threading
import time
import uuid

REPR_IS_EXACT = (bytes, bytearray, complex, range, datetime.date, datetime.time,
                 datetime.datetime, datetime.timedelta, datetime.timezone,
                 uuid.UUID, fractions.Fraction)
SCALARS = (int, float, str)
CONTAINERS = (list, tuple, dict, set, frozenset)


class CallTimeout(BaseException):
    pass


def _canon(node):
    return json.dumps(node, sort_keys=True)


def _name(cls):
    return f"{cls.__module__}.{cls.__qualname__}"


def _opaque(value):
    return {"__type__": "opaque", "class": _name(type(value))}


def _slots(cls):
    slots = cls.__dict__.get("__slots__", ())
    return (slots,) if isinstance(slots, str) else slots


def _plain_state(value):
    """Instance state when default pickling would capture all of it, else None."""
    cls = type(value)
    if dataclasses.is_dataclass(cls) and not hasattr(value, "__dict__"):
        fields = {f.name for f in dataclasses.fields(cls)}
        slots = {s for c in cls.__mro__ for s in _slots(c)}
        return ({f: getattr(value, f) for f in fields}, None) if slots <= fields else None
    if (cls.__reduce__ is not object.__reduce__
            or cls.__reduce_ex__ is not object.__reduce_ex__
            or getattr(cls, "__getstate__", None) is not getattr(object, "__getstate__", None)
            or hasattr(cls, "__getnewargs__") or hasattr(cls, "__getnewargs_ex__")):
        return None
    try:
        func, args, state = value.__reduce_ex__(2)[:3]
    except Exception:  # noqa: BLE001 - C state that cannot be read
        return None
    if func is not copyreg.__newobj__ or args != (cls,):
        return None
    return state if isinstance(state, tuple) else (state, None)


def _encode(value, seen):
    cls = type(value)
    if value is None or cls in (bool, str):
        return value
    if cls is int:
        return value if value.bit_length() < 4096 else {"__type__": "int", "value": hex(value)}
    if cls is float:
        return value if value - value == 0 else {"__type__": "float", "value": repr(value)}
    if cls is decimal.Decimal:
        return {"__type__": "Decimal", "value": str(value)}
    if cls in REPR_IS_EXACT:
        return {"__type__": "repr", "class": _name(cls), "value": repr(value)}
    if id(value) in seen:
        return _opaque(value)
    seen = seen | {id(value)}
    if cls in CONTAINERS:
        if cls is dict:
            body = sorted(([_encode(k, seen), _encode(v, seen)] for k, v in value.items()),
                          key=lambda kv: _canon(kv[0]))
        else:
            body = [_encode(v, seen) for v in value]
            if cls in (set, frozenset):
                body.sort(key=_canon)
        return {"__type__": cls.__name__, "value": body}
    if isinstance(value, enum.Enum):
        return {"__type__": "object", "class": _name(cls),
                "value": [value.name, _encode(value.value, seen)]}
    if cls.__module__ == "numpy" and hasattr(value, "tolist") and hasattr(value, "dtype"):
        plain = value.tolist()
        if type(plain) is cls:
            return _opaque(value)
        return {"__type__": "numpy", "class": f"{_name(cls)}[{value.dtype}]",
                "shape": list(value.shape), "value": _encode(plain, seen)}
    for base in SCALARS + CONTAINERS:
        if isinstance(value, base):
            if any(_slots(c) for c in cls.__mro__):
                return _opaque(value)
            plain = getattr(base, f"__{base.__name__}__")(value) if base in SCALARS else (
                dict(dict.items(value)) if base is dict else base(base.__iter__(value)))
            return {"__type__": "object", "class": _name(cls),
                    "value": [_encode(plain, seen), _encode(getattr(value, "__dict__", None), seen)]}
    state = _plain_state(value)
    if state is None:
        return _opaque(value)
    return {"__type__": "object", "class": _name(cls), "value": [_encode(s, seen) for s in state]}


def encode(value):
    """Exact JSON-safe form: equal encodings mean equal type and content.

    Anything that cannot be captured exactly becomes an "opaque" node.
    Dicts and sets are order-insensitive, as in Python equality.
    """
    try:
        return _encode(value, frozenset())
    except Exception:  # noqa: BLE001 - too deep, or a hostile object
        return _opaque(value)


def revive(value):
    """Corpus JSON -> arguments; {"__type__": "Decimal", "value": "1.00"} is a Decimal."""
    if isinstance(value, list):
        return [revive(v) for v in value]
    if isinstance(value, dict):
        if value.get("__type__") == "Decimal":
            return decimal.Decimal(value["value"])
        return {k: revive(v) for k, v in value.items()}
    return value


def call(obj, item, timeout):
    args, kwargs = revive(item.get("args") or []), revive(item.get("kwargs") or {})
    before = encode([args, kwargs])
    sink, armed = io.StringIO(), True

    def on_alarm(signum, frame):
        if armed:
            raise CallTimeout()

    alarm = bool(timeout) and hasattr(signal, "setitimer")
    late = {"status": "timeout", "error": f"exceeded {timeout}s"}
    start = time.monotonic()
    if alarm:
        signal.signal(signal.SIGALRM, on_alarm)
        signal.setitimer(signal.ITIMER_REAL, timeout)
    try:
        try:
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(io.StringIO()):
                out = obj(*args, **kwargs)
            armed = False
            result = {"status": "ok"}
        except CallTimeout:
            return late
        except BaseException as e:  # noqa: BLE001 - exceptions are data here
            armed = False
            result = {"status": "raise", "error": f"{type(e).__name__}: {e}",
                      "error_type": _name(type(e))}
    except CallTimeout:
        return late
    finally:
        armed = False
        if alarm:
            signal.setitimer(signal.ITIMER_REAL, 0)
    if timeout and time.monotonic() - start > timeout:
        return late
    if result["status"] == "ok":
        result["value"] = encode(out)
    after = encode([args, kwargs])
    if _canon(after) != _canon(before):
        result["args"] = after
    if sink.getvalue():
        result["printed"] = sink.getvalue()
    return result


def foreign_module(root, repo):
    """A loaded module that came from the live repo instead of this checkout."""
    for name, mod in list(sys.modules.items()):
        path = getattr(mod, "__file__", None)
        if not isinstance(path, str):
            continue
        path = os.path.realpath(path)
        if (path.startswith(repo + os.sep) and not path.startswith(root + os.sep)
                and "site-packages" not in path.split(os.sep)):
            return f"{name} was imported from {path}, not from the checkout"
    return None


def loaded_files(root):
    paths = (getattr(mod, "__file__", None) for mod in list(sys.modules.values()))
    real = {os.path.realpath(p) for p in paths if isinstance(p, str) and p.endswith(".py")}
    return sorted(os.path.relpath(p, root) for p in real if p.startswith(root + os.sep))


def line_tracer(root, files):
    """A sys.settrace function, and the executed lines it collects per file."""
    hits = {name: set() for name in files}

    @functools.lru_cache(maxsize=None)
    def lines_of(filename):
        return hits.get(os.path.relpath(os.path.realpath(filename), root))

    def on_call(frame, event, arg):
        lines = lines_of(frame.f_code.co_filename)
        if lines is None:
            return None

        called = bool(frame.f_code.co_flags & inspect.CO_OPTIMIZED)  # not a module or class body

        def on_line(frame, event, arg):
            lines.add((frame.f_lineno, called))
            return on_line
        return on_line

    return on_call, hits


def main() -> int:
    channel = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)
    job = json.load(sys.stdin)
    root = os.path.realpath(job["root"])
    repo = os.path.realpath(job["repo"]) if job.get("repo") else None
    sys.path[0:1] = [os.path.join(root, p) for p in job["path"]]

    def finish(payload):
        channel.write(json.dumps(payload).replace(json.dumps(root)[1:-1], "<checkout>"))
        channel.close()
        return 0

    tracer, hits = line_tracer(root, job["trace"])
    if hits:
        threading.settrace(tracer)
        sys.settrace(tracer)
    try:
        module = importlib.import_module(job["module"])
        obj = module
        for part in job["function"].split("."):
            obj = getattr(obj, part)
    except BaseException as e:  # noqa: BLE001 - report import failure to parent
        return finish({"fatal": f"{type(e).__name__}: {e}"})
    source = os.path.realpath(getattr(module, "__file__", None) or "")
    if not source.startswith(root + os.sep):
        return finish({"fatal": f"{job['module']} resolved to {source or 'a built-in'}, not to "
                                f"the checkout; use --path if the code is under e.g. src/"})

    results = [None] * len(job["items"])
    order = range(len(results))
    for i in reversed(order) if job["reverse"] else order:
        random.seed(job["seed"] + i)
        if "numpy" in sys.modules:
            sys.modules["numpy"].random.seed((job["seed"] + i) % 2 ** 32)
        if hits:  # a timeout raised inside the tracer switches it off
            sys.settrace(tracer)
        results[i] = call(obj, job["items"][i], job["per_call_timeout"])
    sys.settrace(None)
    foreign = repo and foreign_module(root, repo)
    return finish({"fatal": foreign} if foreign else {
        "results": results, "files": loaded_files(root),
        "lines": {name: sorted(lines) for name, lines in hits.items()}})


if __name__ == "__main__":
    raise SystemExit(main())
