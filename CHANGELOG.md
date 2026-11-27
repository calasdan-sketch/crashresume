# Changelog

## 0.1.3 - 2026-11-27

### Fixed
- `crashresume check` with a module that fails while loading (SyntaxError, a bad import inside it, an exception at import) now prints one plain line and exits 2 instead of a traceback.
- `crashresume check --inputs ""` (no inputs) now exits 2 with a message. Before, it exited 0 with "ok: no crash-safety findings" although nothing had been tested.

## 0.1.2 - 2026-11-27

Changes since 0.1.1, the version on PyPI.

### Added
- `python -m crashresume`; `check` ends with one verdict line (`ok: ...` or `needs attention: ... re-run: ...`).
- Branded README with banner and a real transcript; project URLs, classifiers and `license-files` in the package metadata.
- `crashresume check module:factory --inputs a,b,c`: crash-test your own agent from the command line, with a "what to do" line per finding kind. Exit codes 0 pass, 1 findings, 2 bad setup.
- Plain-words errors: string `inputs`, non-callable factory, subject without `step()`; note when `inputs` is empty.
- `crash_before=True` (default): also crash right before each effect is recorded.
- `max_crashes=2`: opt-in double-crash scenarios (O(N^2)); the resume is crashed after each of its effects, then a third clean run is checked.
- `async def` support for subjects' `step()` and `state()`.
- Determinism guard: the baseline runs twice; if the runs differ (compares effect keys and `state()`, not unkeyed effects or payloads), one `nondeterministic_baseline` finding is reported and no crash scenarios run.
- Unkeyed effects are compared by `(kind, repr(payload))` counts, with a report note.
- New findings: `effect_lost` for unkeyed effects that occur fewer times than in the baseline, `effect_changed` for keyed effects re-issued with a different kind or payload.
- `resume_crashed` is now reported for any exception in the crashing run or the resume (not only with `max_crashes=2`), and the remaining crash points still run.
- `crash_swallowed` is also checked on the first crash of `max_crashes=2` scenarios.
- Report note when the baseline records zero effects (`ConformanceReport.notes`); `passed` is unchanged.
- pytest `conform` fixture forwards extra keyword arguments (`crash_before`, `max_crashes`) to `conform`.
- pytest config in `pyproject.toml` (`pythonpath = ["src"]`), so `python -m pytest -q` runs from a clean checkout.

### Changed
- An exception in the crash-free baseline now raises `RuntimeError` mentioning the baseline, chained from the original.
- Empty-string keys are treated as keys (`is not None` checks).
- `InjectedCrash` is a `BaseException`, so `except Exception` in a subject cannot swallow it; `crash_swallowed` is reported when it is swallowed anyway.
- State comparison only happens when the subject defines `state()`.
- Replay de-duplication is exact per scenario.
- An exception raised by `state()` after a resume is reported as `resume_crashed` (naming `state()`) and the remaining crash points still run; in the baseline it raises `RuntimeError` mentioning the baseline.
- Async `state()` now runs on the same event loop as `async step()`.
- Packaging: build requires `setuptools>=77`, ships `py.typed`, version is read from `crashresume.__version__`.

### Fixed
- A `state()` that returns `None` after a resume is no longer skipped: it is reported as `state_lost` (or `resume_diverged`) against a baseline with state. Subjects without `state()` are still not compared.
- A `step()` that returns an awaitable without being `async def` (sync wrapper, `functools.partial`, async `__call__`) is now awaited instead of silently dropped.
- Report and `--selftest` text is ASCII-only (em dash replaced by ` -- `), so printing no longer raises `UnicodeEncodeError` on non-UTF-8 stdout.
- Effect payloads are compared by their `repr` taken when the effect is recorded, so mutating a payload after `ctx.effect(...)` no longer causes a false `effect_changed`.
