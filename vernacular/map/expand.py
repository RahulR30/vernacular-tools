"""Query expansion: bridge the requirement's domain wording to library vocabulary.

Why: requirements deliberately never name targets and are written in the task's
domain ("packages that depend on each other in a loop"), while the library speaks
its own ("strongly connected components", "condensation").  Pure BM25 over the raw
requirement misses most repo targets on such tasks (see lab/notes/W1-15.md).

Expanders map ``(requirement, lib) -> text`` whose terms are added to the query.
They see ONLY the requirement text and the library name (leakage guard).

* :class:`StaticExpander` -- fixed texts keyed by "chain/turn_k" or requirement hash
  (offline eval, replaying cached expansions).
* :class:`LLMExpander` -- one cheap litellm call per turn; needs a model key at run
  time. Results are cached on disk by sha256(lib + requirement) so seeds/ablations
  share the same Map.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Callable, Protocol

PROMPT = """You help search the source code of the Python library `{lib}` for functions \
that a programmer could call to implement a task.

Task description:
<<<
{requirement}
>>>

Rewrite the task as search keywords in {lib}'s own technical vocabulary: the \
algorithms, data structures and concepts involved, and names of {lib} functions or \
classes that are likely relevant. Output 15-30 comma-separated keywords and nothing else."""


class Expander(Protocol):
    def __call__(self, requirement: str, lib: str) -> str: ...


def _key(requirement: str, lib: str) -> str:
    return hashlib.sha256(f"{lib}\n{requirement}".encode()).hexdigest()[:16]


class StaticExpander:
    def __init__(self, table: dict[str, str]):
        self.table = table

    @classmethod
    def from_file(cls, path: str | os.PathLike) -> "StaticExpander":
        return cls({k: v for k, v in json.loads(Path(path).read_text()).items()
                    if not k.startswith("_")})

    def lookup(self, requirement: str, lib: str, turn_key: str | None = None) -> str:
        if turn_key and turn_key in self.table:
            return self.table[turn_key]
        return self.table.get(_key(requirement, lib), "")

    def __call__(self, requirement: str, lib: str) -> str:
        return self.lookup(requirement, lib)


class LLMExpander:
    def __init__(self, model: str | None = None, cache_path: str | os.PathLike | None = None,
                 completion: Callable | None = None, max_tokens: int = 200):
        self.model = model or os.environ.get("VERNACULAR_MAP_EXPAND_MODEL", "")
        self.cache_path = Path(cache_path) if cache_path else None
        self._completion = completion
        self.max_tokens = max_tokens
        self.last_usage: dict = {}

    def _cache(self) -> dict:
        if self.cache_path and self.cache_path.exists():
            try:
                return json.loads(self.cache_path.read_text())
            except Exception:
                return {}
        return {}

    def __call__(self, requirement: str, lib: str) -> str:
        k = _key(requirement, lib)
        cache = self._cache()
        if k in cache:
            self.last_usage = {"cached": True}
            return cache[k]
        if not self.model:
            raise RuntimeError("LLMExpander: set VERNACULAR_MAP_EXPAND_MODEL (litellm model id)")
        completion = self._completion
        if completion is None:
            import litellm  # lazy: only needed when expansion is enabled
            completion = litellm.completion
        resp = completion(model=self.model, temperature=0, max_tokens=self.max_tokens,
                          messages=[{"role": "user", "content": PROMPT.format(
                              lib=lib, requirement=requirement.strip())}])
        text = resp["choices"][0]["message"]["content"] if isinstance(resp, dict) \
            else resp.choices[0].message.content
        usage = resp.get("usage") if isinstance(resp, dict) else getattr(resp, "usage", None)
        self.last_usage = dict(usage) if usage else {}
        text = (text or "").strip()
        if self.cache_path:
            cache[k] = text
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(json.dumps(cache, indent=1))
        return text
