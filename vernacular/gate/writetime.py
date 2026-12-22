"""Write-time "did you mean" nudge (owner: W2-14). Non-blocking ``on_action`` hook.

After every executed (non-submit) action the harness calls ``on_action(ctx, command, observation)``.
We do NOT parse the command. We stat every ``*.py`` under ``W/ext`` and hash files whose
(mtime_ns, size, inode) changed since the previous action; the baseline for the first action of a
turn is the turn-start snapshot. For functions whose normalized AST changed since the previous
action *and* that are gate candidates vs the turn start (new / changed / copied, see policy.md §2),
we run the gate detector (``vernacular.gate.detect.detect``, behavioral; never callee overlap) and
pass its claims through the SAME anti-leak filter as the submit gate (``Gate.run_detector``):
g written/changed by the agent this turn, f pre-existing in the turn-start snapshot, f not a test,
g does not already call f. Surviving claims become one short note appended to the observation:

    note: `avg` looks equivalent to `minilib.core._mean` (agreed on 20/20 inputs) — consider calling it.
      existing: def _mean(xs)  [minilib/core.py:1]

Rate limits: a (g, f) pair is nudged at most once per turn (also across renames of g: keyed on f +
g's normalized body); at most ``max_per_action`` notes per observation and ``max_per_turn`` per turn;
detector wall time is bounded per call (``budget_s``) and per turn (``turn_budget_s``); once the turn
budget is spent the hook goes quiet (logged ``skip_turn_budget``).

Modes (``VERNACULAR_WT_MODE``): ``sync`` (default) runs the detector inside on_action, so the note
lands on the observation of the write that created g. ``async`` starts the detector in a background
thread and delivers its notes on the next action whose call finds them finished (added latency ~0,
nudge is late by >=1 action; stale claims — g changed or gone since — are dropped).

Logging, schema ``vernacular.writetime/1`` (same envelope as ``vernacular.gate/1``):
``schema, ts, wt_id, run_id, chain_id, turn, lib, condition, seed, event``. Events:
  ``wt_action``      one per action that changed ext/ (or delivered async results): step, command[:200],
                     changed_files, delta {new, changed, copied}, candidates, detector{...} (gate's
                     detector log), decision (nudge | no_dup | no_candidates | parse_error |
                     skip_turn_budget | async_started | async_busy), shown[{g,f,evidence}],
                     suppressed[{g,f,why}], message, latency_s (whole hook call), detector_latency_s
  ``wt_resolution``  a nudged (g, f) changed status: resolved_call | resolved_removed | open (H2 comply)
Destinations: ``ctx.notes`` (-> turn JSONL ``hook_notes``, tag ``hook: "writetime"``, plus
``turn_summary``) and the ``VERNACULAR_WT_LOG`` JSONL file if set. Actions with no ext/ change are only
counted (``turn_summary.wt_actions``) and timed (``wt_noop_latency_s_max``).

Shadow (log-only control, H2): ``--hooks vernacular.gate.writetime:writetime_shadow_hooks`` or
``VERNACULAR_WT_SHADOW=1``: identical logging incl. would-be notes and resolution tracking, nothing shown.

Shared turn-start index: ``turn_start_index(snapshot_dir)`` (cached per snapshot, per-file reuse across
turns) is passed to ``Gate(..., before_index=...)``; a gate hook in the same process can pass the same
object so the index is built once per turn.

Load: ``--hooks vernacular.gate.writetime:writetime_hooks``; combine with
``vernacular.map.adapter:map_hooks`` and ``vernacular.gate.hook:gate_hooks`` (CompositeHooks).
Arm name: ``writetime``.
"""

from __future__ import annotations

import functools
import hashlib
import inspect
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from vernacular.gate import hook as _hook
from vernacular.gate.hook import (Gate, ModuleIndexer, SubmissionDiff, WorkspaceIndex, ctx_get,
                                  default_detector, diff_workspaces, index_workspace, module_name)

SCHEMA = "vernacular.writetime/1"
SELF_PKG = "ext"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass
class Nudge:
    g: str
    f: str
    g_hash: str
    step: int
    evidence: dict
    status: str = "open"      # open | resolved_call | resolved_removed


@dataclass
class _Job:
    thread: threading.Thread
    cands: list[str]
    hashes: dict[str, str]    # g -> norm_hash when checked (stale check on delivery)
    after: WorkspaceIndex
    diff: SubmissionDiff
    started: float
    result: dict = field(default_factory=dict)


_TURN_INDEX: dict[str, tuple[tuple, WorkspaceIndex]] = {}   # resolved snapshot dir -> (fingerprint, index)
_LAST_INDEX: list[WorkspaceIndex] = []                       # most recent index (per-file reuse source)


def _fingerprint(root: Path) -> tuple:
    out = []
    for p, rel in _hook.iter_py(root):
        try:
            st = p.stat()
        except OSError:
            continue
        out.append((rel, st.st_mtime_ns, st.st_size))
    return tuple(out)


def turn_start_index(snapshot_dir) -> WorkspaceIndex:
    """Shared turn-start ``index_workspace(snapshot_dir)`` for write-time and gate hooks.

    Cached per resolved snapshot dir and validated by a (path, mtime, size) fingerprint, so a second
    hook in the same process (e.g. ``GateHooks`` building ``Gate(..., before_index=...)``) gets the
    same object for free. A new snapshot (next turn) is indexed with per-file reuse from the last one:
    byte-identical library files are not re-parsed. If ``vernacular.gate.hook`` ever provides its
    own shared cache (``shared_before_index``), that one is used instead so both hooks hit one cache.
    """
    shared = getattr(_hook, "shared_before_index", None)
    if callable(shared):
        return shared(snapshot_dir)
    root = Path(snapshot_dir).resolve()
    fp = _fingerprint(root)
    hit = _TURN_INDEX.get(str(root))
    if hit is not None and hit[0] == fp:
        return hit[1]
    idx = index_workspace(root, reuse=_LAST_INDEX[0] if _LAST_INDEX else None)
    _TURN_INDEX.clear()          # one live turn per process; keep memory bounded
    _TURN_INDEX[str(root)] = (fp, idx)
    _LAST_INDEX[:] = [idx]
    return idx


class WriteTimeNudger:
    """Per-turn state. One instance per (run_id, chain_id, turn)."""

    def __init__(self, snapshot_dir: Path, workspace: Path, *, detect: Callable | None = None,
                 meta: dict | None = None, log_path: Path | None = None, mode: str = "sync",
                 budget_s: float = 8.0, turn_budget_s: float = 60.0, max_per_action: int = 2,
                 max_per_turn: int = 3, k: int = 3, self_k: int = 3, shadow: bool = False):
        self.workspace = Path(workspace).resolve()
        self.snapshot_dir = Path(snapshot_dir).resolve()
        self.meta = dict(meta or {})
        self.log_path = Path(log_path) if log_path else None
        self.mode = mode
        self.shadow = shadow    # log everything (incl. would-be notes and resolutions), show nothing
        self.budget_s, self.turn_budget_s = budget_s, turn_budget_s
        self.max_per_action, self.max_per_turn = max_per_action, max_per_turn
        base = detect or default_detector()
        try:  # the real detector takes retrieval/budget knobs; stubs may not
            self.detect = functools.partial(base, k=k, self_k=self_k, budget_s=budget_s,
                                            per_pair_s=min(4.0, budget_s))
            inspect.signature(self.detect).bind(None, None, candidates=[])
        except (TypeError, ValueError):
            self.detect = base
        # Gate gives us the gate's exact anti-leak filter (Gate.run_detector) and resolution rule
        # (Gate.calls_f, which follows aliases, re-exports and star imports). The turn-start index is
        # the shared one (turn_start_index): per-file reuse across turns, one build per turn.
        self.before: WorkspaceIndex = turn_start_index(self.snapshot_dir)
        self.gate = Gate(snapshot_dir=self.snapshot_dir, workspace=self.workspace, detect=self.detect,
                         meta=self.meta, flag_exact_copies=True, before_index=self.before)
        self.wt_id = uuid.uuid4().hex[:12]
        # file state: rel -> (stat signature | None, sha1); baseline = turn-start ext/ files
        self.files: dict[str, tuple[Any, str]] = {
            rel: (None, h) for rel, (h, _, _) in self.before.files.items() if rel.startswith(SELF_PKG + "/")}
        self.ext_files = {rel: v for rel, v in self.before.files.items() if rel.startswith(SELF_PKG + "/")}
        self.last_hash: dict[str, str] = {q: fi.norm_hash for q, fi in self.before.funcs.items()
                                          if q.startswith(SELF_PKG + ".")}
        self.nudges: list[Nudge] = []
        self.shown_keys: set[tuple[str, str]] = set()   # (f, g_norm_hash) and (f, g)
        self.detector_s = 0.0
        self.n_actions = self.n_changed = self.n_detector_calls = self.n_suppressed = 0
        self.noop_latency_max = 0.0
        self.latencies: list[float] = []
        self.job: _Job | None = None
        self.pending: set[str] = set()      # async: g's changed while a job was running
        self.after: WorkspaceIndex = self._after_index([], [])
        self.last_event: dict = {}
        self._pending_notes: list[dict] = []

    # ------------------------------------------------------------------ change detection
    def _scan(self) -> tuple[list[str], list[str]]:
        """-> (changed_or_added_rels, deleted_rels) under W/ext since the previous call."""
        root = self.workspace / SELF_PKG
        seen, changed = set(), []
        if root.is_dir():
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d != "__pycache__" and not d.startswith(".")]
                for fn in filenames:
                    if not fn.endswith(".py"):
                        continue
                    p = Path(dirpath) / fn
                    rel = p.relative_to(self.workspace).as_posix()
                    seen.add(rel)
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
                    old = self.files.get(rel)
                    if old and old[0] == sig:
                        continue
                    try:
                        h = hashlib.sha1(p.read_bytes()).hexdigest()
                    except OSError:
                        continue
                    self.files[rel] = (sig, h)
                    if not old or old[1] != h:
                        changed.append(rel)
        deleted = [r for r in self.files if r not in seen]
        for r in deleted:
            self.files.pop(r)
        return sorted(changed), sorted(deleted)

    def _after_index(self, changed: list[str], deleted: list[str]) -> WorkspaceIndex:
        """Turn-start index for everything outside ext/ + live ext/ (re-parsed only where changed)."""
        errors = []
        for rel in deleted:
            self.ext_files.pop(rel, None)
        for rel in changed:
            src = (self.workspace / rel).read_text(encoding="utf-8", errors="replace")
            try:
                mi = ModuleIndexer(rel, src)
                self.ext_files[rel] = (self.files[rel][1], mi.functions(), mi.aliases)
            except (SyntaxError, ValueError, RecursionError) as e:
                errors.append(f"{rel}:{getattr(e, 'lineno', '?')}: {getattr(e, 'msg', e)}")
                self.ext_files.pop(rel, None)  # half-written module: treat its functions as absent
        files = {r: v for r, v in self.before.files.items() if not r.startswith(SELF_PKG + "/")}
        files.update(self.ext_files)
        funcs, aliases = {}, {}
        for rel, (_, fis, al) in files.items():
            aliases[module_name(rel)] = al
            for fi in fis:
                funcs.setdefault(fi.qname, fi)
        return WorkspaceIndex(funcs, aliases, errors, files)

    # ------------------------------------------------------------------ main entry
    def on_action(self, ctx: Any, command: str, observation: str) -> str | None:
        t0 = time.monotonic()
        self.n_actions += 1
        step = ctx_get(ctx, "step", 0) or 0
        texts = []
        changed, deleted = self._scan()
        if changed or deleted:
            self.after = self._after_index(changed, deleted)
        if self.job is not None and not self.job.thread.is_alive():
            ev = self._deliver_async(step)
            if ev.get("message"):
                texts.append(ev["message"])
            self._finish(ev, t0, command)
        if changed or deleted:
            self.n_changed += 1
            ev = self._handle_change(step, changed + deleted)
            if ev.get("message"):
                texts.append(ev["message"])
            self._finish(ev, t0, command)
        elif self.mode == "async" and self.pending and self.job is None:
            ev = {"event": "wt_action", "step": step, "changed_files": []}
            self._maybe_start_async(ev)
            self._finish(ev, t0, command)
        else:
            self.noop_latency_max = max(self.noop_latency_max, time.monotonic() - t0)
        if self.shadow:
            return None
        return "\n".join(texts) or None

    def _finish(self, ev: dict, t0: float, command: str):
        ev["latency_s"] = round(time.monotonic() - t0, 4)
        ev["command"] = command[:200]
        self.latencies.append(ev["latency_s"])
        self._log(ev)

    def _turn_candidates(self, after: WorkspaceIndex, qs) -> tuple[list[str], SubmissionDiff]:
        """qs restricted to gate candidates vs the turn start (new/changed/copied, top-level or method),
        plus a diff whose ast_clone shortcuts are restricted to them."""
        diff = diff_workspaces(self.before, after)
        tc = set(diff.candidates)
        cands = sorted(q for q in qs if q in tc and not after.funcs[q].nested)
        sub = SubmissionDiff(diff.new, diff.changed, diff.removed, diff.moved,
                             {q: diff.copied[q] for q in cands if q in diff.copied}, diff.deleted_tests)
        return cands, sub

    def _handle_change(self, step: int, files: list[str]) -> dict:
        after = self.after
        ev: dict[str, Any] = {"event": "wt_action", "step": step, "changed_files": files,
                              "parse_errors": after.parse_errors}
        self._update_resolutions(after, step)
        cur = {q: fi.norm_hash for q, fi in after.funcs.items() if q.startswith(SELF_PKG + ".")}
        delta = [q for q, h in cur.items() if self.last_hash.get(q) != h]
        self.last_hash = cur
        cands, sub = self._turn_candidates(after, delta)
        ev["delta"] = {"new": [q for q in cands if q in sub.new], "changed": [q for q in cands if q in sub.changed],
                       "copied": dict(sub.copied)}
        ev["candidates"] = cands
        if not cands:
            ev["decision"] = "parse_error" if after.parse_errors else "no_candidates"
            return ev
        if self.mode == "async":
            self.pending.update(cands)
            self._maybe_start_async(ev)
            return ev
        if self._over_budget(ev):
            return ev
        det = self._run(cands, after, sub)
        ev.update(self._present(det, after, step))
        return ev

    def _over_budget(self, ev: dict) -> bool:
        if self.detector_s >= self.turn_budget_s:
            ev["decision"] = "skip_turn_budget"
        elif len(self.nudges) >= self.max_per_turn:
            ev["decision"] = "skip_turn_cap"
        else:
            return False
        return True

    def _maybe_start_async(self, ev: dict):
        if self.job is not None:
            ev["decision"] = "async_queued"      # re-checked when the running job is delivered
            ev["pending"] = sorted(self.pending)
            return
        if self._over_budget(ev):
            self.pending.clear()
            return
        cands, sub = self._turn_candidates(self.after, [q for q in self.pending if q in self.after.funcs])
        self.pending.clear()
        if not cands:
            ev["decision"] = "no_candidates"
            return
        self._start_job(cands, self.after, sub)
        ev["decision"] = "async_started"
        ev["async_candidates"] = cands

    def _run(self, cands, after, sub) -> dict:
        t = time.monotonic()
        self.n_detector_calls += 1
        det = self.gate.run_detector(self.workspace, cands, after, sub)
        dt = time.monotonic() - t
        self.detector_s += dt
        det["latency_s"] = round(dt, 4)
        return det

    def _start_job(self, cands, after, sub):
        job = _Job(thread=None, cands=cands, hashes={q: after.funcs[q].norm_hash for q in cands},  # type: ignore
                   after=after, diff=sub, started=time.monotonic())

        def work():
            try:
                job.result = self._run(cands, after, sub)
            except Exception as e:  # fail open, logged on delivery
                job.result = {"kept": [], "log": {"error": f"{type(e).__name__}: {e}"}, "latency_s": 0.0}

        job.thread = threading.Thread(target=work, daemon=True, name=f"wt-{self.wt_id}")
        self.job = job
        job.thread.start()

    def _deliver_async(self, step: int) -> dict:
        job, self.job = self.job, None
        ev: dict[str, Any] = {"event": "wt_action", "step": step, "async_delivery": True,
                              "candidates": job.cands, "changed_files": [],
                              "async_wait_s": round(time.monotonic() - job.started, 4)}
        live = self.after   # stale check against the workspace as of this action's scan
        kept, stale = [], []
        for d in job.result.get("kept", []):
            gi = live.funcs.get(d.g_qname)
            if gi is None or gi.norm_hash != job.hashes.get(d.g_qname) or self.gate.calls_f(gi, d.f_qname, live):
                stale.append({"g": d.g_qname, "f": d.f_qname, "why": "stale"})
            else:
                kept.append(d)
        ev.update(self._present({**job.result, "kept": kept}, live, step))
        ev["suppressed"] = stale + ev.get("suppressed", [])
        return ev

    # ------------------------------------------------------------------ messages & rate limits
    def _present(self, det: dict, after: WorkspaceIndex, step: int) -> dict:
        out: dict[str, Any] = {"detector": det.get("log", {}), "detector_latency_s": det.get("latency_s")}
        shown, suppressed = [], []
        for d in det.get("kept", []):
            gi = after.funcs.get(d.g_qname)
            ghash = gi.norm_hash if gi else ""
            why = None
            if (d.f_qname, d.g_qname) in self.shown_keys or (d.f_qname, ghash) in self.shown_keys:
                why = "already_nudged"
            elif len(self.nudges) >= self.max_per_turn:
                why = "turn_cap"
            elif len(shown) >= self.max_per_action:
                why = "action_cap"
            if why:
                suppressed.append({"g": d.g_qname, "f": d.f_qname, "why": why})
                if why == "already_nudged":   # a later rename of this version is the same g too
                    self.shown_keys |= {(d.f_qname, d.g_qname), (d.f_qname, ghash)}
                continue
            self.shown_keys |= {(d.f_qname, d.g_qname), (d.f_qname, ghash)}
            self.nudges.append(Nudge(d.g_qname, d.f_qname, ghash, step, dict(d.evidence)))
            shown.append(d)
        self.n_suppressed += len(suppressed)
        out["shown"] = [{"g": d.g_qname, "f": d.f_qname, "evidence": d.evidence} for d in shown]
        out["suppressed"] = suppressed
        out["message"] = self.render(shown) if shown else None
        out["decision"] = "nudge" if shown else ("suppressed" if suppressed else "no_dup")
        return out

    def render(self, shown) -> str:
        lines = []
        for d in shown:
            ev = d.evidence or {}
            g_short = d.g_qname.rsplit(".", 1)[-1]
            if ev.get("method") == "ast_clone":
                how = "same code"
            elif ev.get("n_agree") is not None:
                how = f"agreed on {ev['n_agree']}/{ev.get('n_total', ev.get('n_inputs', '?'))} inputs"
            else:
                how = "same behavior"
            lines.append(f"note: `{g_short}` looks equivalent to `{d.f_qname}` ({how}) — consider calling it.")
            fi = self.before.funcs.get(d.f_qname)
            if fi is not None:
                lines.append(f"  existing: {fi.signature[:110]}  [{fi.relpath}:{fi.lineno}]")
        return "\n".join(lines)

    def _update_resolutions(self, after: WorkspaceIndex, step: int):
        """Comply tracking for H2: did the agent call f from g (result used) or delete g?"""
        for n in self.nudges:
            gi = after.funcs.get(n.g)
            if gi is None:
                new = "resolved_removed"
            elif self.gate.calls_f(gi, n.f, after):
                new = "resolved_call"
            else:
                new = "open"
            if new != n.status:
                self._log({"event": "wt_resolution", "step": step, "g": n.g, "f": n.f,
                           "from": n.status, "to": new, "nudged_at_step": n.step})
                n.status = new

    # ------------------------------------------------------------------ logging
    def _log(self, ev: dict):
        rec = {"schema": SCHEMA, "ts": time.time(), "wt_id": self.wt_id, **self.meta, "shadow": self.shadow, **ev}
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
        self.last_event = rec
        self._pending_notes.append(rec)

    def drain(self) -> list[dict]:
        out, self._pending_notes = self._pending_notes, []
        return out

    def turn_summary(self) -> dict:
        st = [n.status for n in self.nudges]
        lat = sorted(self.latencies)
        return {"wt_actions": self.n_actions, "wt_changed_actions": self.n_changed,
                "wt_detector_calls": self.n_detector_calls, "wt_detector_s": round(self.detector_s, 3),
                "wt_nudges": len(st), "wt_resolved_call": st.count("resolved_call"),
                "wt_resolved_removed": st.count("resolved_removed"), "wt_open": st.count("open"),
                "wt_suppressed": self.n_suppressed,
                "wt_latency_s_max": lat[-1] if lat else 0.0,
                "wt_latency_s_median": lat[len(lat) // 2] if lat else 0.0,
                "wt_noop_latency_s_max": round(self.noop_latency_max, 5),
                "wt_detector_errors": self.gate.n_detector_errors}


class WriteTimeHooks:
    """harness/hooks.py adapter: ``pre_turn`` (builds and warms per-turn state; returns "") and
    ``on_action``. ``on_submit`` always accepts (the nudge never blocks)."""

    name = "writetime"

    def __init__(self, detect: Callable | None = None, log_path: Path | str | None = None,
                 mode: str | None = None, shadow: bool | None = None, **kw):
        self.detect = detect
        if shadow is None:
            shadow = os.environ.get("VERNACULAR_WT_SHADOW", "") not in ("", "0")
        if shadow:
            self.name = "wtshadow"
        self.log_path = Path(log_path) if log_path else (
            Path(os.environ["VERNACULAR_WT_LOG"]) if os.environ.get("VERNACULAR_WT_LOG") else None)
        self.mode = mode or os.environ.get("VERNACULAR_WT_MODE", "sync")
        self.kw = {"shadow": shadow, "budget_s": _env_float("VERNACULAR_WT_BUDGET_S", 8.0),
                   "turn_budget_s": _env_float("VERNACULAR_WT_TURN_BUDGET_S", 60.0), **kw}
        self.nudger: WriteTimeNudger | None = None
        self._key: tuple | None = None

    def _for(self, ctx: Any) -> WriteTimeNudger:
        key = (ctx_get(ctx, "run_id"), ctx_get(ctx, "chain_id"), ctx_get(ctx, "turn"))
        if self.nudger is None or key != self._key:
            meta = {"run_id": key[0], "chain_id": key[1], "turn": key[2], "lib": ctx_get(ctx, "lib"),
                    "condition": os.environ.get("VERNACULAR_CONDITION"),
                    "seed": os.environ.get("VERNACULAR_SEED")}
            self.nudger = WriteTimeNudger(ctx_get(ctx, "before_snapshot"), ctx_get(ctx, "workspace"),
                                          detect=self.detect, meta=meta, log_path=self.log_path,
                                          mode=self.mode, **self.kw)
            self._key = key
        return self.nudger

    def pre_turn(self, ctx: Any) -> str:
        n = self._for(ctx)
        _warm(n)
        return ""

    def on_action(self, ctx: Any, command: str, observation: str) -> str | None:
        n = self._for(ctx)
        text = n.on_action(ctx, command, observation)
        self._flush(n, ctx)
        return text

    @staticmethod
    def _flush(n: WriteTimeNudger, ctx: Any):
        notes = ctx_get(ctx, "notes")
        recs = n.drain()
        if isinstance(notes, list) and recs:
            summ = n.turn_summary()
            for r in recs:
                notes.append({"hook": "writetime", **r, "turn_summary": summ})

    def on_submit(self, ctx: Any) -> str | None:
        """Never blocks. Logs the nudge state at submit (H2: open vs resolved at submission)."""
        if ctx_get(ctx, "before_snapshot") is None:
            return None
        n = self._for(ctx)
        n._log({"event": "wt_submit", "step": ctx_get(ctx, "step", 0),
                "nudges": [{"g": x.g, "f": x.f, "status": x.status, "nudged_at_step": x.step} for x in n.nudges],
                "async_job_running": bool(n.job and n.job.thread.is_alive()), "pending": sorted(n.pending)})
        self._flush(n, ctx)
        return None


def _warm(n: WriteTimeNudger):
    """Build the detector's turn-start retrieval index now (pre_turn), not on the first write."""
    try:
        from vernacular.gate import detect as det_mod
        if getattr(n.detect, "func", n.detect) is det_mod.detect:
            det_mod._before_index(n.snapshot_dir)
    except Exception:
        pass


def writetime_hooks() -> WriteTimeHooks:
    return WriteTimeHooks()


def writetime_shadow_hooks() -> WriteTimeHooks:
    """Log-only control arm for H2: same detector, same rate limits, same resolution tracking, but
    nothing is appended to observations (``hooks`` name ``wtshadow``)."""
    return WriteTimeHooks(shadow=True)
