"""Crash/restart conformance: run a subject, then re-run it crashing at every
side-effect boundary, and check the three invariants that matter:

* ``state_lost``       — after restart, the subject's persisted state is empty/gone
                         while the baseline run had state
* ``effect_replayed``  — the same idempotency key was issued twice, or the final
                         effect log contains effects the baseline never produced
* ``resume_diverged``  — the resumed run finished in a different state than the
                         baseline run

The subject is any object with a ``step(input)`` method. The harness owns the
side-effect channel: subjects record effects through ``ctx.effect(...)``, which
is where crashes get injected. Persistence across restart is the subject's job —
the factory is called again to model a fresh process.
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, List, Optional, Sequence


class InjectedCrash(BaseException):
    """Raised inside the subject to simulate a process death at a side effect.

    A BaseException (like KeyboardInterrupt) so a subject's ``except Exception``
    around a tool call cannot swallow it."""


@dataclass(frozen=True)
class Effect:
    kind: str
    payload: Any = None
    key: Optional[str] = None
    seq: int = 0
    payload_repr: str = (
        ""  # repr(payload) at record time; later mutation can't change comparisons
    )


class EffectLog:
    """Durable record of side effects, shared across restarts of one run."""

    def __init__(self) -> None:
        self._effects: List[Effect] = []

    def record(
        self, kind: str, payload: Any = None, key: Optional[str] = None
    ) -> Effect:
        e = Effect(
            kind=kind,
            payload=payload,
            key=key,
            seq=len(self._effects),
            payload_repr=repr(payload),
        )
        self._effects.append(e)
        return e

    @property
    def effects(self) -> List[Effect]:
        return list(self._effects)

    def keys(self) -> List[str]:
        return [e.key for e in self._effects if e.key is not None]


class Context:
    """Handed to the factory on every (re)start; subjects record effects via it.

    ``run_id`` is the scenario namespace: the baseline run uses ``"run"``;
    crash scenario *i* and its resume share ``"run-<i>"``. State that must survive
    a restart but must NOT leak from one scenario into the next should be keyed
    by ``ctx.run_id`` (e.g. an in-memory ``stores.setdefault(ctx.run_id, ...)``).
    """

    def __init__(
        self,
        run_id: str,
        log: EffectLog,
        crash_at: Optional[int] = None,
        crash_before: bool = False,
    ) -> None:
        self.run_id = run_id
        self.effects = log
        self._log = log
        self._crash_at = crash_at
        self._crash_before = crash_before
        self._count = 0
        self.crash_fired = False

    def effect(
        self, kind: str, payload: Any = None, key: Optional[str] = None
    ) -> Effect:
        """Record a side effect. By default the crash is injected right after
        this call, modelling: side effect committed, process died before the
        checkpoint. With ``crash_before`` it is injected before the effect is
        recorded: process died before the effect committed."""
        self._count += 1
        if (
            self._crash_before
            and self._crash_at is not None
            and self._count >= self._crash_at
        ):
            self.crash_fired = True
            raise InjectedCrash(f"crash injected before effect #{self._count} ({kind})")
        e = self._log.record(kind, payload, key)
        if self._crash_at is not None and self._count >= self._crash_at:
            self.crash_fired = True
            raise InjectedCrash(f"crash injected after effect #{self._count} ({kind})")
        return e


@dataclass(frozen=True)
class Finding:
    kind: str  # state_lost | effect_replayed | effect_lost | effect_changed | resume_diverged | resume_crashed | crash_swallowed
    crash_after: int  # which effect boundary the crash was injected at
    detail: str
    crash_point: str = ""  # "after #k" or "before #k"


@dataclass
class ConformanceReport:
    crash_points: int = 0
    unkeyed_effects: int = 0
    findings: List[Finding] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.findings

    def __bool__(self) -> bool:
        return self.passed

    def __str__(self) -> str:
        head = (
            f"conformance: {self.crash_points} crash point(s) tested, "
            f"{len(self.findings)} finding(s)"
        )
        note = (
            f"\n  note: {self.unkeyed_effects} unkeyed effect(s) compared by kind+payload"
            " -- give them keys for exact checks"
            if self.unkeyed_effects
            else ""
        )
        note += "".join(f"\n  note: {n}" for n in self.notes)
        if not self.findings:
            return head + " -- PASS" + note
        body = "\n".join(
            f"  [{f.kind}] crash {(f.crash_point or 'after').split()[0]} effect #{f.crash_after}: {f.detail}"
            for f in self.findings
        )
        return head + "\n" + body + note


def _is_empty(value: Any) -> bool:
    """Deep emptiness: None, empty containers, or containers whose contents are
    all empty. Numbers are never empty (0 is data, not absence)."""
    if value is None or value is False:
        return True
    if isinstance(value, str):
        return value == ""
    if isinstance(value, dict):
        return all(_is_empty(v) for v in value.values())
    if isinstance(value, (list, tuple, set)):
        return len(value) == 0 or all(_is_empty(v) for v in value)
    return False


def _unkeyed(effects: Sequence[Effect]) -> Counter:
    return Counter((e.kind, e.payload_repr) for e in effects if e.key is None)


_NO_STATE = (
    object()
)  # subject has no state(); distinct from a state() that returns None


def _snapshot(agent: Any) -> Any:
    """Observable state of a subject: its ``state()`` result (None included), or
    ``_NO_STATE`` (no state comparison) when it has none. Opt-in by design: comparing raw attributes
    flags identity-compared objects (DB handles, stores) as divergence."""
    state = getattr(agent, "state", None)
    if not callable(state):
        return _NO_STATE
    result = state()
    if inspect.iscoroutine(result):
        return asyncio.run(result)
    return result


class _StateError(Exception):
    """state() raised; ``__cause__`` is the original exception."""


def _run(
    factory: Callable[[Context], Any],
    inputs: Sequence[Any],
    ctx: Context,
    want_state: bool = False,
) -> Any:
    """Run the subject; returns ``(agent, snapshot)``. state() is only called
    after every step finished (never after an InjectedCrash), and for async
    subjects on the same event loop as step(). A state() failure is raised as
    ``_StateError`` so callers can tell it from a step failure."""
    agent = factory(ctx)
    if not callable(getattr(agent, "step", None)):
        raise RuntimeError(
            "the object your factory returned has no step(input) method;"
            " crashresume drives your agent by calling step() once per input"
        )

    async def steps(pending: Any, rest: Sequence[Any]) -> Any:
        if pending is not None:
            await pending
        for item in rest:
            r = agent.step(item)
            if inspect.isawaitable(r):
                await r
        if not want_state:
            return None
        try:
            state = getattr(agent, "state", None)
            if not callable(state):
                return _NO_STATE
            result = state()
            return await result if inspect.isawaitable(result) else result
        except Exception as exc:
            raise _StateError() from exc

    if inspect.iscoroutinefunction(agent.step):
        return agent, asyncio.run(
            steps(None, inputs)
        )  # one event loop per run; InjectedCrash propagates
    for i, item in enumerate(inputs):
        r = agent.step(item)
        if inspect.isawaitable(
            r
        ):  # sync wrapper/partial/async __call__ returning a coroutine
            return agent, asyncio.run(steps(r, inputs[i + 1 :]))
    if not want_state:
        return agent, None
    try:
        return agent, _snapshot(agent)
    except Exception as exc:
        raise _StateError() from exc


def _compare(
    findings: List[Finding],
    k: int,
    point: str,
    log: EffectLog,
    final_state: Any,
    base_keys: List[str],
    base_unkeyed: Counter,
    base_state: Any,
    base_keyed: dict,
) -> None:
    """Check one resumed scenario against the baseline, appending to ``findings``."""

    def add(kind: str, detail: str) -> None:
        findings.append(Finding(kind, k, detail, point))

    final_effects = log.effects
    final_keys = [e.key for e in final_effects if e.key is not None]

    # 1. duplicate idempotency keys in the final log
    seen: set = set()
    reported: set = set()
    for key in final_keys:
        if key in seen:
            add("effect_replayed", f"key {key!r} issued more than once")
            reported.add(key)
        seen.add(key)

    # 2. keyed effects the baseline never issued (beyond one occurrence)
    extra = [key for key in final_keys if final_keys.count(key) > base_keys.count(key)]
    for key in sorted(set(extra)):
        if key not in reported:
            add("effect_replayed", f"key {key!r} appears more often than in baseline")

    # 2b. unkeyed effects, matched by (kind, repr(payload)) counts
    final_unkeyed = _unkeyed(final_effects)
    for kind, payload in sorted(final_unkeyed):
        if final_unkeyed[(kind, payload)] > base_unkeyed[(kind, payload)]:
            add(
                "effect_replayed",
                f"{kind} {payload} issued more often than in baseline"
                " (unkeyed, matched by kind+payload)",
            )

    # 2c. lost unkeyed effects, same kind+payload matching
    for kind, payload in sorted(base_unkeyed):
        if final_unkeyed[(kind, payload)] < base_unkeyed[(kind, payload)]:
            add(
                "effect_lost",
                f"{kind} {payload} issued less often than in baseline"
                " (unkeyed, matched by kind+payload)",
            )

    # 2d. keyed effects whose kind or payload changed
    changed: set = set()
    for e in final_effects:
        if (
            e.key is not None
            and e.key in base_keyed
            and e.key not in changed
            and (e.kind, e.payload_repr) != base_keyed[e.key]
        ):
            changed.add(e.key)
            add(
                "effect_changed",
                f"key {e.key!r} re-issued as {e.kind} {e.payload!r},"
                f" baseline had {base_keyed[e.key][0]} {base_keyed[e.key][1]}",
            )

    # 3. keyed effects that vanished
    for key in sorted(set(base_keys) - set(final_keys)):
        add("effect_lost", f"key {key!r} never re-issued after resume")

    # 4. state invariants (only when the subject exposes comparable state).
    #    A subject that reconciles against the committed effect log may start
    #    from an empty checkpoint and still converge — that is fine. We flag
    #    state only when the loss survives the whole resume: final state is
    #    empty while the baseline had state (state_lost), or non-empty but
    #    different (resume_diverged).
    if base_state is not _NO_STATE and final_state is not _NO_STATE:
        if _is_empty(final_state) and not _is_empty(base_state):
            add(
                "state_lost",
                f"final state {final_state!r} is empty but baseline state was {base_state!r}",
            )
        elif final_state != base_state:
            add(
                "resume_diverged",
                f"final state {final_state!r} != baseline {base_state!r}",
            )


def _first_difference(
    keys1: List[str], keys2: List[str], state1: Any, state2: Any
) -> str:
    for i, (a, b) in enumerate(itertools.zip_longest(keys1, keys2), start=1):
        if a != b:
            return f"effect key #{i}: {a!r} vs {b!r}"
    if state1 != state2:
        return f"state: {state1!r} vs {state2!r}"
    return ""


def conform(
    factory: Callable[[Context], Any],
    inputs: Iterable[Any],
    run_id: str = "run",
    crash_before: bool = True,
    max_crashes: int = 1,
) -> ConformanceReport:
    """Run ``factory(ctx) -> subject`` to completion, then re-run it crashing at
    every effect boundary and compare against the baseline.

    For N baseline effects there are N crash-after scenarios (effect committed,
    process died before the checkpoint) and, with ``crash_before=True``, N more
    crash-before scenarios (process died before the effect committed; the
    resume must still issue it exactly once).

    ``max_crashes=2`` also crashes each scenario's resume after each of its
    effects and then resumes a third time with no crash. That is O(N^2)
    scenarios, all counted in ``crash_points``. ``resume_crashed`` means the resume (or, with
    ``max_crashes=2``, a later run) raised an exception. Those
    scenarios use run_id ``"run-<i>-<j>"``.

    Each crash point is an independent scenario: the factory is called again
    from scratch (baseline state included). Key per-scenario durable state by
    ``ctx.run_id`` so scenarios don't contaminate each other — see Context.
    """
    if max_crashes not in (1, 2):
        raise ValueError("max_crashes must be 1 or 2")
    if not callable(factory):
        raise TypeError(
            "factory must be a function (or class) that takes ctx and returns your"
            " agent, e.g. conform(lambda ctx: MyAgent(ctx), inputs=[...])"
        )
    if isinstance(inputs, (str, bytes)):
        raise TypeError(
            "inputs must be a list of items, e.g. inputs=['job-1', 'job-2']; a plain"
            " string would be split into single characters"
        )
    inputs = list(inputs)

    def baseline(rid: str, log: EffectLog) -> Any:
        try:
            return _run(factory, inputs, Context(rid, log), want_state=True)[1]
        except Exception as exc:
            where = "subject failed"
            if isinstance(exc, _StateError):
                where, exc = "subject's state() failed", exc.__cause__
            raise RuntimeError(
                f"{where} in the crash-free baseline, before any crash was injected: "
                f"{type(exc).__name__}: {exc}"
            ) from exc

    baseline_log = EffectLog()
    base_state = baseline(run_id, baseline_log)
    base_effects = baseline_log.effects
    base_keys = [e.key for e in base_effects if e.key is not None]
    base_keyed = {
        e.key: (e.kind, e.payload_repr) for e in base_effects if e.key is not None
    }

    # determinism guard: a second baseline must match the first, or every
    # crash comparison below would be noise
    log2 = EffectLog()
    state2 = baseline(f"{run_id}-baseline-2", log2)
    diff = _first_difference(base_keys, log2.keys(), base_state, state2)
    if diff:
        return ConformanceReport(
            findings=[
                Finding(
                    "nondeterministic_baseline",
                    0,
                    f"two baseline runs differ ({diff}); crash results would be noise"
                    " -- make keys/state deterministic (seed, fixed clock)",
                )
            ]
        )
    base_unkeyed = _unkeyed(base_effects)

    n = len(base_effects)
    points = [(k, False) for k in range(1, n + 1)]
    if crash_before:
        points += [(k, True) for k in range(1, n + 1)]
    report = ConformanceReport(
        crash_points=len(points), unkeyed_effects=sum(base_unkeyed.values())
    )
    if not inputs:
        report.notes.append("inputs is empty: nothing was sent to your agent")
    if n == 0:
        report.notes.append(
            "no effects observed: nothing was tested; route side effects through ctx.effect"
        )

    def crashed(k: int, point: str, where: str, exc: Exception) -> None:
        report.findings.append(
            Finding(
                "resume_crashed",
                k,
                f"{where} raised {type(exc).__name__}: {exc}",
                point,
            )
        )

    for i, (k, before) in enumerate(points, start=1):
        run_id_k = f"{run_id}-{i}"
        point = f"{'before' if before else 'after'} #{k}"

        log = EffectLog()
        ctx = Context(run_id_k, log, crash_at=k, crash_before=before)
        try:
            _run(factory, inputs, ctx)
        except InjectedCrash:
            pass  # expected
        except Exception as exc:
            crashed(k, point, "crashing run", exc)
            continue
        else:
            if ctx.crash_fired:
                report.findings.append(
                    Finding(
                        "crash_swallowed",
                        k,
                        "subject caught InjectedCrash; crash scenario not exercised",
                        point,
                    )
                )
                continue

        # restart: fresh process model, same durable log
        try:
            _, final_state = _run(
                factory, inputs, Context(run_id_k, log), want_state=True
            )
        except _StateError as exc:
            crashed(k, point, "state()", exc.__cause__)
            continue
        except Exception as exc:
            crashed(k, point, "resume", exc)
            continue
        _compare(
            report.findings,
            k,
            point,
            log,
            final_state,
            base_keys,
            base_unkeyed,
            base_state,
            base_keyed,
        )

        # max_crashes=2: same first crash, then crash the resume after each of
        # its effects, then resume a third time with no crash.
        for j in itertools.count(1):
            if max_crashes < 2:
                break
            run_id_kj = f"{run_id_k}-{j}"
            point_j = f"{point}, resume crash after #{j}"
            log = EffectLog()
            ctx1 = Context(run_id_kj, log, crash_at=k, crash_before=before)
            try:
                _run(factory, inputs, ctx1)
            except InjectedCrash:
                pass
            except Exception as exc:
                crashed(k, point_j, "crashing run", exc)
                break
            else:
                if ctx1.crash_fired:
                    report.findings.append(
                        Finding(
                            "crash_swallowed",
                            k,
                            "subject caught InjectedCrash; crash scenario not exercised",
                            point_j,
                        )
                    )
                    break
            ctx = Context(run_id_kj, log, crash_at=j)
            try:
                _run(factory, inputs, ctx)
            except InjectedCrash:
                pass
            except Exception as exc:
                crashed(k, point_j, "resume", exc)
                break
            else:
                if ctx.crash_fired:
                    report.findings.append(
                        Finding(
                            "crash_swallowed",
                            k,
                            "subject caught InjectedCrash; crash scenario not exercised",
                            point_j,
                        )
                    )
                break  # or: the resume finished before reaching effect #j
            report.crash_points += 1
            try:
                _, final_state = _run(
                    factory, inputs, Context(run_id_kj, log), want_state=True
                )
            except _StateError as exc:
                crashed(k, point_j, "state()", exc.__cause__)
                continue
            except Exception as exc:
                crashed(k, point_j, "third (clean) run", exc)
                continue
            _compare(
                report.findings,
                k,
                point_j,
                log,
                final_state,
                base_keys,
                base_unkeyed,
                base_state,
                base_keyed,
            )

    return report
