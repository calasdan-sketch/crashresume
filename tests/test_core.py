"""Core conformance-engine tests.

Every factory here keys its durable store by ``ctx.run_id`` so that each crash
scenario starts from the same initial state as the baseline — the documented
isolation protocol.
"""

from crashresume import ConformanceReport, Context, EffectLog, InjectedCrash, conform


class Store:
    def __init__(self):
        self.data = {}


class Stores:
    """Per-scenario stores, isolated by run_id."""

    def __init__(self):
        self.d = {}

    def get(self, ctx):
        return self.d.setdefault(ctx.run_id, Store())


class GoodAgent:
    def __init__(self, ctx: Context, store: Store):
        self.ctx, self.store = ctx, store
        self.done = set(store.data.get("done", set()))

    def step(self, item):
        key = f"process:{item}"
        if item in self.done or key in self.ctx.effects.keys():
            self.done.add(item)
            self.store.data["done"] = set(self.done)
            return
        self.ctx.effect("process", item, key=key)
        self.done.add(item)
        self.store.data["done"] = set(self.done)

    def state(self):
        return {"done": sorted(self.store.data.get("done", set()))}


class LazyAgent:
    def __init__(self, ctx: Context, store: Store):
        self.ctx = ctx
        self.done = []

    def step(self, item):
        self.ctx.effect("process", item, key=f"process:{item}")
        self.done.append(item)

    def state(self):
        return {"done": list(self.done)}


class ReplayAgent:
    def __init__(self, ctx: Context, store: Store):
        self.ctx, self.store = ctx, store

    def step(self, item):
        self.ctx.effect("process", item, key=f"process:{item}")
        self.store.data.setdefault("done", set()).add(item)

    def state(self):
        return {"done": sorted(self.store.data.get("done", set()))}


class UnkeyedAgent:
    """No idempotency keys; harness falls back to state comparison only."""

    def __init__(self, ctx: Context, store: Store):
        self.ctx, self.store = ctx, store
        self.n = store.data.get("n", 0)

    def step(self, item):
        if self.n >= 3:
            return
        self.ctx.effect("process", item)
        self.n += 1
        self.store.data["n"] = self.n

    def state(self):
        return {"n": self.n}


def test_good_agent_passes():
    stores = Stores()
    report = conform(lambda ctx: GoodAgent(ctx, stores.get(ctx)), ["a", "b", "c"])
    assert isinstance(report, ConformanceReport)
    assert report.passed, str(report)
    assert report.crash_points == 6  # 3 after-effect + 3 before-effect crashes


def test_lazy_agent_flagged_as_replay():
    stores = Stores()
    report = conform(lambda ctx: LazyAgent(ctx, stores.get(ctx)), ["a", "b"])
    assert not report.passed
    assert any(f.kind == "effect_replayed" for f in report.findings)


def test_replay_agent_flagged():
    stores = Stores()
    report = conform(lambda ctx: ReplayAgent(ctx, stores.get(ctx)), ["a", "b"])
    assert not report.passed
    assert any(f.kind == "effect_replayed" for f in report.findings)


def test_unkeyed_refire_is_flagged_by_kind_and_payload():
    # UnkeyedAgent saves its counter after the effect, so a crash in between
    # makes the resume re-send the same unkeyed effect.
    stores = Stores()
    report = conform(
        lambda ctx: UnkeyedAgent(ctx, stores.get(ctx)), ["a", "b", "c", "d"]
    )
    replays = [f for f in report.findings if f.kind == "effect_replayed"]
    assert replays and "(unkeyed, matched by kind+payload)" in replays[0].detail, str(
        report
    )
    assert report.unkeyed_effects == 3
    assert "note: 3 unkeyed effect(s) compared by kind+payload" in str(report)


def test_unkeyed_resume_safe_agent_passes_with_note():
    stores = Stores()

    class Agent:
        def __init__(self, ctx, store):
            self.ctx, self.store = ctx, store

        def step(self, item):
            if ("email", item) in [
                (e.kind, e.payload) for e in self.ctx.effects.effects
            ]:
                return
            self.ctx.effect("email", item)

    report = conform(lambda ctx: Agent(ctx, stores.get(ctx)), ["a", "b"])
    assert report.passed, str(report)
    assert "note: 2 unkeyed effect(s)" in str(report)


def test_no_effects_trivially_passes():
    class Silent:
        def step(self, item):
            pass

    report = conform(lambda ctx: Silent(), ["x"])
    assert report.passed and report.crash_points == 0


def test_state_lost_when_subject_stops_reading_after_lost_checkpoint():
    # classic offset-commit failure: checkpoint lost, subject wrongly believes
    # the stream is exhausted -> final state empty though baseline had state
    stores = Stores()

    class Agent:
        def __init__(self, ctx, store):
            self.ctx, self.store = ctx, store

        def step(self, item):
            if self.store.data.get("exhausted"):
                return
            self.ctx.effect("e", item, key=item)
            self.store.data.setdefault("done", []).append(item)

        def state(self):
            return {"done": list(self.store.data.get("done", []))}

    def factory(ctx):
        store = stores.get(ctx)
        if ctx.run_id not in (
            "run",
            "run-baseline-2",
        ):  # simulate: checkpoint lost in the crash
            store.data["done"] = []
            store.data["exhausted"] = True
        return Agent(ctx, store)

    report = conform(factory, ["a", "b"])
    assert any(f.kind == "state_lost" for f in report.findings), str(report)


def test_resume_diverged_when_final_state_differs():
    stores = Stores()

    class Agent:
        def __init__(self, ctx, store):
            self.ctx, self.store = ctx, store

        def step(self, item):
            key = f"e:{item}"
            if key in self.ctx.effects.keys():
                return
            self.ctx.effect("e", item, key=key)
            self.store.data.setdefault("done", []).append(item)

        def state(self):
            return {"done": sorted(self.store.data.get("done", []))}

    def factory(ctx):
        store = stores.get(ctx)
        if ctx.run_id not in ("run", "run-baseline-2"):
            store.data["done"] = ["ghost"]  # corrupted but non-empty checkpoint
        return Agent(ctx, store)

    report = conform(factory, ["a", "b"])
    assert any(f.kind == "resume_diverged" for f in report.findings), str(report)


def test_crash_injected_at_every_boundary():
    stores = Stores()
    seen = []

    class Recorder:
        def __init__(self, ctx, store):
            self.ctx, self.store = ctx, store
            self.done = set(store.data.get("done", set()))

        def step(self, item):
            if item in self.done or item in self.ctx.effects.keys():
                self.done.add(item)
                self.store.data["done"] = set(self.done)
                return
            seen.append((self.ctx.run_id, tuple(self.ctx.effects.keys())))
            self.ctx.effect("e", item, key=item)
            self.done.add(item)
            self.store.data["done"] = set(self.done)

    conform(lambda ctx: Recorder(ctx, stores.get(ctx)), ["1", "2"])
    run_ids = [r[0] for r in seen]
    assert len(set(run_ids)) >= 3


def test_report_str_lists_findings():
    stores = Stores()
    report = conform(lambda ctx: ReplayAgent(ctx, stores.get(ctx)), ["a"])
    text = str(report)
    assert "effect_replayed" in text and "crash after effect #1" in text


def test_effect_log_shared_across_restart():
    log = EffectLog()
    ctx = Context("r", log)
    ctx.effect("a", key="k1")
    assert log.keys() == ["k1"]


def test_injected_crash_raised_after_recording():
    log = EffectLog()
    ctx = Context("r", log, crash_at=1)
    try:
        ctx.effect("charge", key="pay:1")
        raised = False
    except InjectedCrash:
        raised = True
    assert raised and log.keys() == ["pay:1"]


def test_scenarios_are_isolated():
    # the baseline must not poison crash scenarios via shared durable state
    stores = Stores()
    starts = []

    class Agent:
        def __init__(self, ctx, store):
            self.ctx, self.store = ctx, store
            self.done = set(store.data.get("done", set()))
            starts.append((ctx.run_id, sorted(self.done)))

        def step(self, item):
            key = f"e:{item}"
            if key in self.ctx.effects.keys():
                self.store.data.setdefault("done", set()).add(item)  # heal from log
                return
            self.ctx.effect("e", item, key=key)
            self.store.data.setdefault("done", set()).add(item)

        def state(self):
            return {"done": sorted(self.store.data.get("done", set()))}

    report = conform(lambda ctx: Agent(ctx, stores.get(ctx)), ["a", "b"])
    assert report.passed, str(report)
    # the FIRST construction of every scenario starts from an empty checkpoint
    # (resumes within a scenario may see that scenario's crash-run state)
    first_seen = {}
    for rid, done in starts:
        first_seen.setdefault(rid, done)
    assert all(done == [] for done in first_seen.values())


def test_no_state_method_means_no_state_comparison():
    # A subject holding an identity-compared handle (a store) and no state()
    # must not be flagged as diverged just because the handle differs.
    stores = Stores()

    class Agent:
        def __init__(self, ctx, store):
            self.ctx, self.store = ctx, store

        def step(self, item):
            key = f"e:{item}"
            if key not in self.ctx.effects.keys():
                self.ctx.effect("e", item, key=key)

    report = conform(lambda ctx: Agent(ctx, stores.get(ctx)), ["a", "b"])
    assert report.passed, str(report)


class CatchAllAgent(GoodAgent):
    """Wraps the tool call in ``except Exception`` as real agents do."""

    def step(self, item):
        try:
            super().step(item)
        except Exception:
            pass


def test_except_exception_cannot_swallow_injected_crash():
    stores = Stores()
    report = conform(lambda ctx: CatchAllAgent(ctx, stores.get(ctx)), ["a", "b"])
    assert report.passed, str(report)
    assert issubclass(InjectedCrash, BaseException) and not issubclass(
        InjectedCrash, Exception
    )


def test_except_baseexception_reports_crash_swallowed():
    stores = Stores()

    class Swallower(GoodAgent):
        def step(self, item):
            try:
                super().step(item)
            except BaseException:
                pass

    report = conform(lambda ctx: Swallower(ctx, stores.get(ctx)), ["a", "b"])
    assert any(f.kind == "crash_swallowed" for f in report.findings), str(report)


class EagerCheckpointAgent:
    """Marks the job done BEFORE calling the effect: a crash in between loses it."""

    def __init__(self, ctx, store):
        self.ctx, self.store = ctx, store

    def step(self, item):
        done = self.store.data.setdefault("done", set())
        if item in done:
            return
        done.add(item)
        self.ctx.effect("process", item, key=f"process:{item}")


def test_crash_before_effect_catches_eager_checkpoint():
    def factory():
        stores = Stores()
        return lambda ctx: EagerCheckpointAgent(ctx, stores.get(ctx))

    after_only = conform(factory(), ["a", "b"], crash_before=False)
    assert after_only.passed, str(after_only)
    report = conform(factory(), ["a", "b"])
    lost = [f for f in report.findings if f.kind == "effect_lost"]
    assert lost and all(f.crash_point.startswith("before #") for f in lost), str(report)
    assert report.crash_points == 4
    assert "crash before effect #" in str(report)


class ReconcileOnceAgent:
    """Reconciles against the effect log on the first resume only, then trusts
    its checkpoint: safe after one crash, re-fires after a second."""

    def __init__(self, ctx, store):
        self.ctx, self.store = ctx, store
        done = store.data.setdefault("done", set())
        if ctx.effects.keys() and not store.data.get("reconciled"):
            done.update(k.split(":", 1)[1] for k in ctx.effects.keys())
            store.data["reconciled"] = True

    def step(self, item):
        done = self.store.data["done"]
        if item in done:
            return
        self.ctx.effect("process", item, key=f"process:{item}")
        done.add(item)


def test_second_crash_flagged_only_with_max_crashes_2():
    def factory():
        stores = Stores()
        return lambda ctx: ReconcileOnceAgent(ctx, stores.get(ctx))

    single = conform(factory(), ["a", "b", "c"])
    assert single.passed, str(single)
    double = conform(factory(), ["a", "b", "c"], max_crashes=2)
    replays = [f for f in double.findings if f.kind == "effect_replayed"]
    assert replays and all("resume crash after #" in f.crash_point for f in replays), (
        str(double)
    )


def test_good_agent_passes_double_crash():
    stores = Stores()
    report = conform(
        lambda ctx: GoodAgent(ctx, stores.get(ctx)), ["a", "b", "c"], max_crashes=2
    )
    assert report.passed, str(report)
    assert report.crash_points > 6


def test_resume_crashed_when_third_run_raises():
    stores = Stores()

    class Agent(GoodAgent):
        def __init__(self, ctx, store):
            super().__init__(ctx, store)
            store.data["starts"] = store.data.get("starts", 0) + 1
            if store.data["starts"] >= 3:
                raise ValueError("corrupt checkpoint")

    report = conform(lambda ctx: Agent(ctx, stores.get(ctx)), ["a", "b"], max_crashes=2)
    assert any(
        f.kind == "resume_crashed" and "corrupt checkpoint" in f.detail
        for f in report.findings
    ), str(report)


class AsyncGoodAgent(GoodAgent):
    async def step(self, item):
        GoodAgent.step(self, item)

    async def state(self):
        return GoodAgent.state(self)


class AsyncReplayAgent(ReplayAgent):
    async def step(self, item):
        ReplayAgent.step(self, item)


def test_async_good_agent_passes():
    stores = Stores()
    report = conform(lambda ctx: AsyncGoodAgent(ctx, stores.get(ctx)), ["a", "b", "c"])
    assert report.passed, str(report)
    assert report.crash_points == 6


def test_async_replay_agent_flagged():
    stores = Stores()
    report = conform(lambda ctx: AsyncReplayAgent(ctx, stores.get(ctx)), ["a", "b"])
    assert any(f.kind == "effect_replayed" for f in report.findings), str(report)


def test_uuid_keyed_agent_reports_only_nondeterministic_baseline():
    import uuid

    class Agent:
        def __init__(self, ctx):
            self.ctx = ctx

        def step(self, item):
            self.ctx.effect("e", item, key=str(uuid.uuid4()))

    report = conform(lambda ctx: Agent(ctx), ["a", "b"])
    assert [f.kind for f in report.findings] == ["nondeterministic_baseline"], str(
        report
    )
    assert "crash results would be noise" in report.findings[0].detail


def test_nondeterministic_state_is_reported():
    calls = []

    class Agent:
        def __init__(self, ctx):
            self.ctx = ctx

        def step(self, item):
            calls.append(item)

        def state(self):
            return len(calls)

    report = conform(lambda ctx: Agent(ctx), ["a"])
    assert [f.kind for f in report.findings] == ["nondeterministic_baseline"], str(
        report
    )


def test_prefix_keys_are_reported_separately():
    # resume re-fires 'ab' and fires a new key 'a': both must be reported,
    # 'a' must not be hidden by the finding for 'ab' (old substring match)
    class Agent:
        def __init__(self, ctx):
            self.ctx = ctx
            self.resumed = bool(ctx.effects.keys())

        def step(self, item):
            self.ctx.effect("e", item, key="ab")
            if self.resumed:
                self.ctx.effect("e", item, key="a")

    report = conform(lambda ctx: Agent(ctx), ["x"], crash_before=False)
    details = [f.detail for f in report.findings]
    assert any(d.startswith("key 'ab'") for d in details), str(report)
    assert any(d.startswith("key 'a'") for d in details), str(report)


def test_resume_exception_becomes_finding():
    class Agent:
        def __init__(self, ctx):
            self.ctx = ctx
            if ctx.effects.effects:
                raise RuntimeError("boom on resume")

        def step(self, item):
            self.ctx.effect("e", item, key=item)

    report = conform(lambda ctx: Agent(ctx), ["a", "b"], crash_before=False)
    crashed = [f for f in report.findings if f.kind == "resume_crashed"]
    assert len(crashed) == report.crash_points == 2, str(report)
    assert "RuntimeError: boom on resume" in crashed[0].detail
    assert not report.passed


def test_baseline_exception_raises_clear_error():
    class Agent:
        def __init__(self, ctx):
            pass

        def step(self, item):
            raise ValueError("bad")

    import pytest

    with pytest.raises(RuntimeError, match="baseline") as ei:
        conform(lambda ctx: Agent(ctx), ["a"])
    assert isinstance(ei.value.__cause__, ValueError)


def test_lost_unkeyed_effect_flagged():
    stores = Stores()

    class Agent:
        def __init__(self, ctx):
            self.ctx, self.store = ctx, stores.get(ctx)

        def step(self, item):
            done = self.store.data.setdefault("done", set())
            if item in done:
                return
            done.add(item)  # checkpoint first, then the unkeyed effect
            self.ctx.effect("charge", item)

        def state(self):
            return sorted(self.store.data["done"])

    report = conform(lambda ctx: Agent(ctx), ["a", "b"])
    lost = [
        f
        for f in report.findings
        if f.kind == "effect_lost" and f.crash_point.startswith("before")
    ]
    assert lost and "kind+payload" in lost[0].detail, str(report)


def test_keyed_effect_payload_change_flagged():
    class Agent:
        def __init__(self, ctx):
            self.ctx = ctx
            self.resumed = bool(ctx.effects.effects)

        def step(self, item):
            if self.resumed and item in [e.key for e in self.ctx.effects.effects]:
                return
            self.ctx.effect("charge", 200 if self.resumed else 100, key="k-a")

    report = conform(lambda ctx: Agent(ctx), ["a"], crash_before=False)
    assert any(f.kind == "effect_changed" for f in report.findings), str(report)


def test_empty_string_key_is_a_key():
    class Agent:
        def __init__(self, ctx):
            self.ctx = ctx

        def step(self, item):
            if "" not in self.ctx.effects.keys():
                self.ctx.effect("e", item, key="")

    report = conform(lambda ctx: Agent(ctx), ["a"])
    assert report.crash_points == 2
    assert report.passed, str(report)
    assert not any(f.kind == "nondeterministic_baseline" for f in report.findings)


def test_max_crashes_2_first_crash_swallowed():
    from collections import Counter

    calls = Counter()

    class Agent:
        def __init__(self, ctx):
            self.ctx = ctx
            calls[ctx.run_id] += 1
            self.swallow = (
                calls[ctx.run_id] == 1
            )  # only the first (crashing) run per scenario

        def step(self, item):
            try:
                self.ctx.effect("e", item, key=item)
            except BaseException:
                if not self.swallow:
                    raise

    report = conform(lambda ctx: Agent(ctx), ["a"], max_crashes=2, crash_before=False)
    swallowed = [f for f in report.findings if f.kind == "crash_swallowed"]
    assert swallowed, str(report)
    assert (
        swallowed[0].crash_point == "after #1"
    )  # first-crash label, no resume-crash-after suffix


def test_zero_effects_note():
    class Silent:
        def step(self, item):
            pass

    report = conform(lambda ctx: Silent(), [])
    assert report.passed
    assert (
        "no effects observed: nothing was tested; route side effects through ctx.effect"
        in str(report)
    )


class StateRaises:
    """state() raises in every non-baseline run when ``fail`` is set."""

    def __init__(self, ctx, fail):
        self.ctx, self.fail = ctx, fail

    def step(self, item):
        if item not in self.ctx.effects.keys():
            self.ctx.effect("e", item, key=item)

    def state(self):
        if self.fail and self.ctx.run_id not in ("run", "run-baseline-2"):
            raise ValueError("boom")
        return {"x": 1}


def test_state_exception_reported_as_resume_crashed():
    bad = conform(lambda ctx: StateRaises(ctx, True), ["a", "b"])
    twin = conform(lambda ctx: StateRaises(ctx, False), ["a", "b"])
    crashed = [f for f in bad.findings if f.kind == "resume_crashed"]
    assert crashed and all(
        "state()" in f.detail and "ValueError" in f.detail for f in crashed
    )
    assert bad.crash_points == twin.crash_points
    assert len(crashed) == bad.crash_points


def test_state_exception_in_baseline_is_runtime_error():
    import pytest

    class Bad(StateRaises):
        def state(self):
            raise ValueError("boom")

    with pytest.raises(RuntimeError, match="baseline") as ei:
        conform(lambda ctx: Bad(ctx, True), ["a"])
    assert isinstance(ei.value.__cause__, ValueError)


def test_async_state_runs_on_step_loop():
    import asyncio

    seen = []

    class A:
        def __init__(self, ctx):
            self.ctx = ctx

        async def step(self, item):
            self.loop = asyncio.get_running_loop()
            if item not in self.ctx.effects.keys():
                self.ctx.effect("e", item, key=item)

        async def state(self):
            same = asyncio.get_running_loop() is self.loop
            seen.append(same)
            return {"same": True}

    report = conform(lambda ctx: A(ctx), ["a"])
    assert report.passed, str(report)
    assert seen and all(seen)


def test_payload_mutation_after_effect_is_not_effect_changed():
    class A:
        def __init__(self, ctx):
            self.ctx = ctx

        def step(self, item):
            if "k" in self.ctx.effects.keys():
                return
            p = {"n": []}
            self.ctx.effect("charge", p, key="k")
            p["n"].append(1)

    report = conform(lambda ctx: A(ctx), ["a"], max_crashes=2)
    assert not any(f.kind == "effect_changed" for f in report.findings), str(report)


def test_state_returning_none_after_resume_is_state_lost():
    class A:
        def __init__(self, ctx):
            self.ctx = ctx

        def step(self, item):
            if item not in self.ctx.effects.keys():
                self.ctx.effect("e", item, key=item)

        def state(self):
            return {"n": 2} if self.ctx.run_id in ("run", "run-baseline-2") else None

    report = conform(A, ["a", "b"])
    assert any(f.kind == "state_lost" for f in report.findings)


def test_subject_without_state_has_no_state_findings():
    class A:
        def __init__(self, ctx):
            self.ctx = ctx

        def step(self, item):
            if item not in self.ctx.effects.keys():
                self.ctx.effect("e", item, key=item)

    assert conform(A, ["a", "b"]).passed


class _Wrapped:
    """step() is a plain def returning a coroutine."""

    def __init__(self, ctx, replay=False):
        self.ctx, self.replay = ctx, replay

    def step(self, item):
        return self._s(item)

    async def _s(self, item):
        if self.replay or item not in self.ctx.effects.keys():
            self.ctx.effect("e", item, key=item)


def test_sync_step_returning_coroutine_is_awaited():
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        report = conform(_Wrapped, ["a", "b"])
    assert report.passed and report.crash_points > 0


def test_sync_step_returning_coroutine_catches_replay():
    report = conform(lambda ctx: _Wrapped(ctx, replay=True), ["a", "b"])
    assert any(f.kind == "effect_replayed" for f in report.findings)


def test_report_text_is_ascii():
    class Unkeyed:
        def __init__(self, ctx):
            self.ctx = ctx

        def step(self, item):
            if not self.ctx.effects.effects:
                self.ctx.effect("e", item)

    assert "--" in str(conform(Unkeyed, ["a"]))
    str(conform(Unkeyed, ["a"])).encode("ascii")
    bad = conform(lambda ctx: _Wrapped(ctx, replay=True), ["a"])
    assert bad.findings
    str(bad).encode("ascii")


def test_state_raising_on_third_run_names_state():
    import re

    class A(StateRaises):
        def state(self):
            if re.fullmatch(r"run-\d+-\d+", self.ctx.run_id):
                raise ValueError("boom")
            return {"x": 1}

    report = conform(lambda ctx: A(ctx, True), ["a", "b"], max_crashes=2)
    assert any("state()" in f.detail for f in report.findings)


# ---- round 4: plain-words input errors ----
import pytest as _pt  # noqa: E402 - round-4 tests keep their imports beside them

from crashresume import conform as _conform  # noqa: E402


class _Ok:
    def __init__(self, ctx):
        self.ctx = ctx

    def step(self, x):
        self.ctx.effect("e", x, key=x)


def test_string_inputs_rejected_with_hint():
    with _pt.raises(TypeError, match=r"inputs must be a list"):
        _conform(_Ok, "abc")


def test_non_callable_factory_rejected():
    with _pt.raises(TypeError, match="factory must be a function"):
        _conform(_Ok(None), ["a"])


def test_subject_without_step_is_plain_error():
    class NoStep:
        def __init__(self, ctx):
            pass

    with _pt.raises(RuntimeError, match="no step"):
        _conform(NoStep, ["a"])


def test_empty_inputs_note():
    r = _conform(_Ok, [])
    assert r.passed and any("inputs is empty" in n for n in r.notes)
