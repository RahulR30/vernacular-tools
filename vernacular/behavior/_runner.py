"""Subprocess runner: import one function from one checkout, replay a corpus.

Reads a JSON job on stdin: {sys_path, module, function, seed,
per_call_timeout, items: [{args, kwargs}]}. Writes JSON results on stdout:
[{status: "ok"|"raise"|"timeout", value: <encoded>, error: "Type: msg"}].

Runs standalone (no vernacular imports) so the target checkout owns sys.path.
Isolation, not a security sandbox: same trust level as running the repo's tests.
"""
import contextlib
import copy
import decimal
import importlib
import io
import json
import random
import signal
import sys


class CallTimeout(BaseException):
    pass


def _alarm(signum, frame):
    raise CallTimeout()


def encode(value):
    """JSON-safe encoding that preserves Decimal and tuple/set distinctions."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if value != value:
            return {"__type__": "float", "value": "nan"}
        if value in (float("inf"), float("-inf")):
            return {"__type__": "float", "value": "inf" if value > 0 else "-inf"}
        return value
    if isinstance(value, decimal.Decimal):
        return {"__type__": "Decimal", "value": str(value)}
    if isinstance(value, (list, tuple)):
        return {"__type__": "tuple" if isinstance(value, tuple) else "list",
                "value": [encode(v) for v in value]}
    if isinstance(value, (set, frozenset)):
        return {"__type__": "set", "value": [encode(v) for v in sorted(value, key=repr)]}
    if isinstance(value, dict):
        return {"__type__": "dict",
                "value": [[encode(k), encode(v)] for k, v in value.items()]}
    return {"__type__": "repr", "class": type(value).__name__, "value": repr(value)}


def main() -> int:
    job = json.load(sys.stdin)
    for path in reversed(job["sys_path"]):
        sys.path.insert(0, path)
    try:
        obj = importlib.import_module(job["module"])
        for part in job["function"].split("."):
            obj = getattr(obj, part)
    except BaseException as e:  # noqa: BLE001 - report import failure to parent
        json.dump({"fatal": f"{type(e).__name__}: {e}"}, sys.stdout)
        return 0

    timeout = job.get("per_call_timeout") or 0
    use_alarm = bool(timeout) and hasattr(signal, "setitimer")
    results = []
    for i, item in enumerate(job["items"]):
        random.seed(job.get("seed", 0) + i)
        try:
            import numpy
            numpy.random.seed((job.get("seed", 0) + i) % (2 ** 32))
        except ImportError:
            pass
        args = copy.deepcopy(item.get("args") or [])
        kwargs = copy.deepcopy(item.get("kwargs") or {})
        sink = io.StringIO()
        if use_alarm:
            old = signal.signal(signal.SIGALRM, _alarm)
            signal.setitimer(signal.ITIMER_REAL, timeout)
        try:
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                out = obj(*args, **kwargs)
            results.append({"status": "ok", "value": encode(out)})
        except CallTimeout:
            results.append({"status": "timeout", "error": f"exceeded {timeout}s"})
        except BaseException as e:  # noqa: BLE001 - exceptions are data here
            results.append({"status": "raise",
                            "error": f"{type(e).__name__}: {e}"[:300],
                            "error_type": type(e).__name__})
        finally:
            if use_alarm:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, old)
    json.dump({"results": results}, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
