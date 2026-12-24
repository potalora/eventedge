"""Deterministic timeout-boundary tests for the shared source fetch fan-out."""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch

from tradingagents.strategies.orchestration.data_acquisition import _gather_with_timeout


@dataclass(frozen=True)
class _Completion:
    value: Any = None
    error: Exception | None = None
    def apply(self, future: Future) -> None:
        future.set_result(self.value) if self.error is None else future.set_exception(self.error)


class _NonBlockingFuture(Future):
    def result(self, timeout: float | None = None) -> Any:
        if not self.done(): raise AssertionError("result() called for a pending future")
        return super().result(timeout=timeout)


class _SyntheticExecutor:
    def __init__(self) -> None:
        self.futures: list[Future] = []
        self.submissions: list[tuple[Callable[..., Any], tuple[Any, ...]]] = []
        self.shutdown_calls: list[tuple[bool, bool]] = []
    def submit(self, fn: Callable[..., Any], *args: Any) -> Future:
        fut: Future = _NonBlockingFuture()
        self.futures.append(fut); self.submissions.append((fn, args)); return fut
    def shutdown(self, *, wait: bool, cancel_futures: bool) -> None:
        self.shutdown_calls.append((wait, cancel_futures))


def _run_boundary(fetches, *, at_snap: dict[int, _Completion], after_snap: dict[int, _Completion] | None = None, timeout_s: float = 0.125):
    executor, wait_calls = _SyntheticExecutor(), []
    def _wait(futures, timeout):
        ordered = tuple(futures); wait_calls.append((ordered, timeout))
        for i, c in at_snap.items(): c.apply(executor.futures[i])
        done = {executor.futures[i] for i in at_snap}
        not_done = set(ordered) - done
        for i, c in (after_snap or {}).items():
            assert executor.futures[i] in not_done
            c.apply(executor.futures[i])
        return done, not_done
    with patch("tradingagents.strategies.orchestration.data_acquisition.ThreadPoolExecutor", return_value=executor), \
         patch("tradingagents.strategies.orchestration.data_acquisition.wait", new=_wait):
        out = _gather_with_timeout(
            fetches, timeout_s=timeout_s,
            error_factory=lambda _n, exc: {"error": f"timeout after {timeout_s:g}s" if isinstance(exc, TimeoutError) else f"{type(exc).__name__}: {exc}"},
        )
    assert len(wait_calls) == 1 and wait_calls[0] == (tuple(executor.futures), timeout_s)
    return out, executor, executor.futures


def test_gather_timeout_snapshot_partitions_late_completions_order_and_empty() -> None:
    success = {"quotes": [{"ticker": "SPY", "close": 100.0}]}
    out1, ex1, f1 = _run_boundary({"successful": (lambda: success, ()), "failed": (lambda: None, ())}, at_snap={0: _Completion(value=success), 1: _Completion(error=RuntimeError("provider returned HTTP 500"))})
    assert out1 == {"successful": success, "failed": {"error": "RuntimeError: provider returned HTTP 500"}}
    assert f1[0].result() is success and isinstance(f1[1].exception(), RuntimeError) and ex1.shutdown_calls == [(False, True)]

    out2, ex2, f2 = _run_boundary({"late_success": (lambda m: m, ("s",)), "late_error": (lambda m: m, ("e",))}, at_snap={}, after_snap={0: _Completion(value={"v": "too late"}), 1: _Completion(error=ValueError("late provider failure"))})
    assert out2 == {"late_success": {"error": "timeout after 0.125s"}, "late_error": {"error": "timeout after 0.125s"}}
    assert f2[0].result() == {"v": "too late"} and str(f2[1].exception()) == "late provider failure" and ex2.shutdown_calls == [(False, True)]

    def _never(label: str): raise AssertionError(f"unexpectedly ran {label}")
    out3, ex3, _ = _run_boundary({"ready": (_never, ("ready",)), "empty": (_never, ("empty",)), "pending": (_never, ("pending",)), "broken": (_never, ("broken",))}, at_snap={0: _Completion(value={"v": "ready"}), 1: _Completion(value={}), 3: _Completion(error=LookupError("missing payload"))})
    assert list(out3) == ["ready", "empty", "pending", "broken"]
    assert out3 == {"ready": {"v": "ready"}, "empty": {}, "pending": {"error": "timeout after 0.125s"}, "broken": {"error": "LookupError: missing payload"}}
    assert ex3.submissions == [(_never, (k,)) for k in ("ready", "empty", "pending", "broken")] and ex3.shutdown_calls == [(False, True)]

    with patch("concurrent.futures.ThreadPoolExecutor", side_effect=AssertionError("no executor")):
        assert _gather_with_timeout({}, timeout_s=0.125) == {}
