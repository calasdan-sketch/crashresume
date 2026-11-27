"""crashresume CLI: a self-test demo that exercises good and bad agents."""

from __future__ import annotations

import argparse
import sys
from typing import Any, Dict

from . import __version__
from .core import Context, conform


class _Store:
    """Stand-in for durable storage shared across process restarts."""

    def __init__(self) -> None:
        self.data: Dict[str, Any] = {}


class _Stores:
    """Per-scenario durable stores, isolated by ctx.run_id (see README)."""

    def __init__(self) -> None:
        self.d: Dict[str, _Store] = {}

    def get(self, ctx) -> "_Store":
        return self.d.setdefault(ctx.run_id, _Store())


class GoodAgent:
    """Persists after every input and reconciles against committed effects."""

    def __init__(self, ctx: Context, store: _Store) -> None:
        self.ctx = ctx
        self.store = store
        self.done = set(store.data.get("done", set()))

    def step(self, item: str) -> None:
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


class ReplayAgent:
    """Persists state but re-issues effects for everything on resume."""

    def __init__(self, ctx: Context, store: _Store) -> None:
        self.ctx = ctx
        self.store = store

    def step(self, item: str) -> None:
        self.ctx.effect("process", item, key=f"process:{item}")  # always fires
        self.store.data.setdefault("done", set()).add(item)

    def state(self):
        return {"done": sorted(self.store.data.get("done", set()))}


class LostAgent:
    """Loses its checkpoint and wrongly believes the stream is exhausted."""

    def __init__(self, ctx: Context, store: _Store) -> None:
        self.ctx = ctx
        self.store = store

    def step(self, item: str) -> None:
        if self.store.data.get("exhausted"):
            return
        self.ctx.effect("process", item, key=f"process:{item}")
        self.store.data.setdefault("done", []).append(item)

    def state(self):
        return {"done": list(self.store.data.get("done", []))}


HINTS = {
    "effect_replayed": "an effect fired twice after restart. Before doing the work, check ctx.effects.keys() for your key and skip if present.",
    "effect_lost": "an effect that should happen never happened after restart. Make sure the resume still performs every step.",
    "effect_changed": "the same key was re-issued with different content. Keep payloads deterministic.",
    "state_lost": "your saved state was empty after restart. Save progress to durable storage after each step.",
    "resume_diverged": "the resumed run ended in a different state than a clean run. Check what you persist and reload.",
    "crash_swallowed": "your code caught the injected crash. Do not use 'except BaseException' around effects.",
    "resume_crashed": "your agent raised an error during crash or resume. Fix that error first.",
    "nondeterministic_baseline": "two clean runs differed. Remove uuid/clock randomness from keys and state.",
}


def _check(target: str, inputs_arg: str, max_crashes: int) -> int:
    import importlib

    if ":" not in target:
        print(
            "crashresume: target must look like module:factory, e.g. myagent:make_agent",
            file=sys.stderr,
        )
        return 2
    modname, _, attr = target.partition(":")
    sys.path.insert(0, "")  # let users point at a module in the current folder
    try:
        factory = getattr(importlib.import_module(modname), attr)
    except ImportError as exc:
        print(
            f"crashresume: could not import {modname!r} ({exc}). Run from the folder that holds it.",
            file=sys.stderr,
        )
        return 2
    except AttributeError:
        print(f"crashresume: module {modname!r} has no name {attr!r}.", file=sys.stderr)
        return 2
    except (
        Exception
    ) as exc:  # the user's module failed while loading (SyntaxError, bad import, ...)
        print(
            f"crashresume: importing {modname!r} failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 2
    items = [i for i in inputs_arg.split(",") if i != ""]
    if not items:
        print(
            "crashresume: --inputs is empty: give at least one input, e.g. --inputs a,b,c",
            file=sys.stderr,
        )
        return 2
    try:
        report = conform(factory, items, max_crashes=max_crashes)
    except (TypeError, RuntimeError, ValueError) as exc:
        print(f"crashresume: {exc}", file=sys.stderr)
        return 2
    print(report)
    for kind in sorted({f.kind for f in report.findings}):
        print(f"  what to do ({kind}): {HINTS.get(kind, 'see the README')}")
    if report.passed:
        print(
            "ok: no crash-safety findings for these inputs (a pass is not a proof; see README limits)."
        )
    else:
        print(
            f"needs attention: fix the findings above, then re-run: crashresume check {target} --inputs {inputs_arg}"
        )
    return 0 if report.passed else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="crashresume", description=__doc__.splitlines()[0]
    )
    ap.add_argument("--version", action="version", version=f"crashresume {__version__}")
    ap.add_argument(
        "--selftest", action="store_true", help="run the built-in good/bad agent demo"
    )
    sub = ap.add_subparsers(dest="cmd")
    ck = sub.add_parser(
        "check",
        help="crash-test your own agent: crashresume check module:factory --inputs a,b,c",
    )
    ck.add_argument(
        "target", help="module:factory, where factory(ctx) returns your agent"
    )
    ck.add_argument(
        "--inputs", required=True, help="comma-separated inputs sent to step()"
    )
    ck.add_argument("--max-crashes", type=int, choices=(1, 2), default=1)
    args = ap.parse_args(argv)
    if args.cmd == "check":
        return _check(args.target, args.inputs, args.max_crashes)
    if not args.selftest:
        ap.print_help()
        return 0

    inputs = ["a", "b", "c"]
    ok = True

    good_stores = _Stores()
    good = conform(lambda ctx: GoodAgent(ctx, good_stores.get(ctx)), inputs)
    print("GoodAgent (persist + reconcile against committed effects):")
    print(" ", good)
    ok &= good.passed

    replay_stores = _Stores()
    replay = conform(lambda ctx: ReplayAgent(ctx, replay_stores.get(ctx)), inputs)
    print("ReplayAgent (re-fires effects on resume):")
    print(" ", replay)
    ok &= not replay.passed and any(
        f.kind == "effect_replayed" for f in replay.findings
    )

    lost_stores = _Stores()

    def make_lost(ctx):
        store = lost_stores.get(ctx)
        if ctx.run_id not in ("run", "run-baseline-2"):  # checkpoint lost in the crash
            store.data["done"] = []
            store.data["exhausted"] = True
        return LostAgent(ctx, store)

    lost = conform(make_lost, inputs)
    print("LostAgent (checkpoint lost, wrongly believes stream is done):")
    print(" ", lost)
    ok &= not lost.passed and any(f.kind == "state_lost" for f in lost.findings)

    print("\nselftest:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
