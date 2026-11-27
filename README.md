<!-- Image URLs are absolute on purpose: GitHub resolves relative paths, PyPI does not. -->
![crashresume: Prove your agent survives a crash.](https://raw.githubusercontent.com/calasdan-sketch/crashresume/main/docs/brand/crashresume-banner.png)

**crashresume kills and restarts your AI agent at every side-effect point, then checks it did not lose state or repeat a charge.**

```bash
pip install crashresume && crashresume --selftest
```

Needs Python 3.9 or newer. `--selftest` shows one good agent and two broken ones. To test your own agent, with no test file to write:

```bash
crashresume check myagent:make_agent --inputs job-1,job-2,job-3
```

Real output from a throwaway folder, for an agent that charges for each job but never checks what it already did (`myagent.py` is four lines: it calls `ctx.effect("charge", x, key="charge:" + x)` in `step`):

```text
$ crashresume check myagent:Agent --inputs job-1,job-2
conformance: 4 crash point(s) tested, 4 finding(s)
  [effect_replayed] crash after effect #1: key 'charge:job-1' issued more than once
  [effect_replayed] crash after effect #2: key 'charge:job-1' issued more than once
  [effect_replayed] crash after effect #2: key 'charge:job-2' issued more than once
  [effect_replayed] crash before effect #2: key 'charge:job-1' issued more than once
  what to do (effect_replayed): an effect fired twice after restart. Before doing the work, check ctx.effects.keys() for your key and skip if present.
needs attention: fix the findings above, then re-run: crashresume check myagent:Agent --inputs job-1,job-2
(exit code 1)
```

- **Crashes it at every side effect.** It runs your agent once as a baseline, then crashes it right after and right before each effect you record with `ctx.effect`, restarts it through your factory and compares.
- **Checks three things.** State not lost (`state_lost`), no effect repeated (`effect_replayed`, e.g. a double charge) and the resumed run ends where a clean run does (`resume_diverged`).
- **Tells you what to do.** Each finding kind comes with a plain "what to do" line. Exit code 0 = pass, 1 = findings, 2 = bad setup. Works from pytest too (a `conform` fixture is registered).

[![CI](https://github.com/calasdan-sketch/crashresume/actions/workflows/ci.yml/badge.svg)](https://github.com/calasdan-sketch/crashresume/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/crashresume)](https://pypi.org/project/crashresume/)
![License](https://img.shields.io/badge/license-MIT-blue)
![Python](https://img.shields.io/badge/python-%3E%3D3.9-blue)

---

## Limits up front

This simulates crashes inside one Python process (it raises an exception at each `ctx.effect` call). It does not kill real processes, network calls or databases, and it only sees side effects you route through `ctx.effect`. It finds bugs; a pass is not a proof for your whole system.

## What it checks

| Invariant | Meaning |
|---|---|
| `state_lost` | after restart, persisted state is gone while the baseline had state |
| `effect_replayed` | the same idempotency key fired twice (e.g. a double charge), or an unkeyed effect fired more often than in the baseline |
| `resume_diverged` | the resumed run finished in a different state than the baseline |

More findings can appear:

| Finding | Meaning |
|---|---|
| `effect_lost` | a baseline idempotency key was never issued after resume, or an unkeyed effect (matched by kind+payload) occurs fewer times than in the baseline |
| `effect_changed` | a keyed effect was re-issued with the same key but a different kind or payload than in the baseline (effect order is not checked) |
| `crash_swallowed` | the subject caught the injected crash |
| `resume_crashed` | the crashing run or the resume raised an exception; the finding names the crash point and the exception type and message, and the remaining crash points still run |

An exception in the baseline run (before any crash is injected) is not a finding: `conform` raises `RuntimeError` whose message says the subject failed in the crash-free baseline, chained from the original exception.

### Double crash (opt-in)

`conform(..., max_crashes=2)` also crashes each resume after each of its own effects, then resumes a third time with no crash, and checks that final run like any other. This catches recovery code that is safe after one crash but not after a crash during recovery. It costs O(N²) scenarios for N effects, so it is off by default (`max_crashes=1`).

Real agent frameworks hit exactly these failures: streamed state vanishes on cancel, a payment succeeds but the client times out, the resumed run re-issues the payment. `crashresume` makes that testable without a framework — the subject is any object with a `step(input)` method. `step` and `state()` may be `async def`, or `step` may be any callable that returns an awaitable (a sync wrapper, `functools.partial`, a decorated function): each run then drives all inputs through one `asyncio.run` call. `ctx.effect` itself stays synchronous.

## Install

```bash
pip install crashresume
```

## Usage

```python
from crashresume import conform

def make_agent(ctx):                 # called once per (re)start — model a fresh process
    return MyAgent(ctx, store=DB)    # your persistence lives in DB

report = conform(make_agent, inputs=["job-1", "job-2", "job-3"])
assert report.passed, str(report)
```

Your agent records side effects through the harness-owned context:

```python
class MyAgent:
    def __init__(self, ctx, store):
        self.ctx = ctx
        self.store = store
        self.done = set(store.load("done"))

    def step(self, job):
        key = f"charge:{job}"
        # resume-safe: skip what was checkpointed OR already committed
        # (the crash lands after the effect, before the checkpoint)
        if job in self.done or key in self.ctx.effects.keys():
            self.done.add(job)
            self.store.save("done", self.done)
            return
        self.ctx.effect("charge", job, key=key)
        self.done.add(job)
        self.store.save("done", self.done)

    def state(self):                     # opt-in state comparison
        return sorted(self.done)
```

Checking only `self.done` is not enough: a crash between the effect and the checkpoint makes the resume re-fire the charge, which the harness reports as `effect_replayed`.

After every crash the full `inputs` list is sent again (this models at-least-once redelivery), so the subject must skip inputs it has already processed.

The harness runs a baseline, then re-runs crashing right after each recorded effect (side effect committed, process dead before checkpoint — the nastiest real-world case), restarts via your factory, and compares state and effect logs. By default (`crash_before=True`) it also re-runs crashing right *before* each effect is recorded (process died before the effect committed); the resume must then still issue every baseline key exactly once, or you get `effect_lost`. So N recorded effects give 2N crash points; pass `crash_before=False` for the after-effect crashes only. Each finding names its crash point (`crash before effect #2`, `crash after effect #1`).

### Per-scenario state (important)

Each crash point is an **independent scenario** — your factory is called from scratch each time. Durable state that must survive a restart but must not leak between scenarios should be keyed by `ctx.run_id` (the baseline uses `"run"` and is run a second time as `"run-baseline-2"`; crash scenario *i* and its resume share `"run-<i>"`; with `max_crashes=2`, double-crash scenarios use `"run-<i>-<j>"`):

```python
stores = {}

def make_agent(ctx):
    store = stores.setdefault(ctx.run_id, Store())   # fresh per scenario
    return MyAgent(ctx, store)                        # durable within the scenario
```

If your durable store is a real database, reset its fixture per scenario the same way.

## pytest plugin

A `conform` fixture is registered automatically:

```python
def test_agent_is_crash_safe(conform):
    conform(lambda ctx: MyAgent(ctx, store=DB), inputs=["a", "b", "c"])
```

The fixture forwards extra keyword arguments to `crashresume.conform`, e.g. `conform(factory, inputs, max_crashes=2, crash_before=False)`.

## Command line

```bash
crashresume --selftest   # runs a conforming agent plus two broken ones and verifies the findings
crashresume check module:factory --inputs a,b,c [--max-crashes 2]   # crash-test your own agent
python -m crashresume --help                                         # same as the crashresume command
```

## Notes

- `InjectedCrash` derives from `BaseException` (like `KeyboardInterrupt`), so an `except Exception:` around a tool call cannot swallow it. A subject that catches it anyway (`except BaseException:`) and finishes its run gets a `crash_swallowed` finding: that crash scenario was not exercised.
- Effects recorded without a `key` are compared by count of `(kind, repr(payload))`. That is weaker than a key: two legitimately identical effects look the same. The report prints `note: N unkeyed effect(s) compared by kind+payload -- give them keys for exact checks` whenever the baseline had any.
- Unkeyed effects are also checked for loss: if an unkeyed `(kind, repr(payload))` occurs fewer times after resume than in the baseline, the finding is `effect_lost` (matched by kind+payload).
- Keys are compared with `is not None`, so an empty-string key `""` counts as a key.
- The baseline runs twice. If the two runs differ in effect keys or `state()` (for example keys built from `uuid4()` or the clock), the report has one finding, `nondeterministic_baseline`, naming the first difference, and no crash scenarios run: their results would be noise.
- If the baseline records zero effects, the report adds a note (`no effects observed: nothing was tested; route side effects through ctx.effect`) and still passes. Subjects that record no effects through `ctx` pass trivially — route real side effects through `ctx.effect` or the harness cannot observe them.
- `state_lost` vs `resume_diverged`: an empty state after restart is "lost"; a non-empty but different final state is "diverged". Expose a `state()` method to opt into state comparison; without one, only effects are checked.
- Persistence-agnostic: the subject owns persistence (SQLite, Redis, files, framework checkpoints); the harness only sees `ctx.effect` calls and `state()`. No specific backend is tested here.

## License

MIT: see [LICENSE](LICENSE).
