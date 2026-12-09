"""Ratcheting AST guard against new direct mocks of DataAcquisitionService or DailyRunner._screen_for_horizon.

New tests touching data sources, parsers, strategy screens, or pipeline health/coverage
gates should replay genuine captured wires through ``RealWireReplay``
(``tests/fixtures/real_payloads/replay.py``) -> real adapters / ``DataAcquisitionService`` -> ``DailyRunner``
rather than mocking ``DataAcquisitionService`` methods or ``DailyRunner._screen_for_horizon``.

Scope: lightweight static ratchet against accidental/direct mock creep (paired with PR review
for indirect or dynamic test workarounds). Existing legacy sites are capped in
``LEGACY_BOUNDARY_MOCK_LIMITS`` and may only shrink.
"""

from __future__ import annotations

import ast
import inspect
from collections.abc import Iterator
from pathlib import Path

from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = REPO_ROOT / "tests"

DATA_ACQUISITION_METHODS: frozenset[str] = frozenset(
    name
    for name, obj in inspect.getmembers(DataAcquisitionService)
    if not name.startswith("__") and callable(obj)
)

MOCK_CONSTRUCTORS: frozenset[str] = frozenset(
    {"Mock", "MagicMock", "AsyncMock", "NonCallableMock", "NonCallableMagicMock", "SimpleNamespace"}
)

# Exact per-file baseline of legacy boundary mocks/overrides (>0).
# Never add new files or increase limits; lower/remove entries as legacy tests migrate to RealWireReplay.
LEGACY_BOUNDARY_MOCK_LIMITS: dict[str, int] = {
    "tests/long_haul/virtual_exchange.py": 1,
    "tests/test_30day_simulation.py": 6,
    "tests/test_candidate_provider_classification.py": 2,
    "tests/test_cohort_lifecycle.py": 5,
    "tests/test_cohort_signal_membership.py": 1,
    "tests/test_enrichment_deadline.py": 1,
    "tests/test_experiment_cli.py": 4,
    "tests/test_full_year_lifecycle.py": 2,
    "tests/test_multi_cohort_shared_db_lifecycle.py": 2,
    "tests/test_outcome_availability.py": 1,
    "tests/test_reset_part_b_regressions.py": 1,
    "tests/test_runtime_model_budget.py": 2,
    "tests/test_shared_policy_volatility_evidence.py": 3,
    "tests/test_short_history_clean_eligibility.py": 1,
    "tests/test_w3_orch_fixes.py": 2,
    "tests/test_w5_fixes.py": 3,
    "tests/test_w6_fixes.py": 4,
}


def _dotted_name(node: ast.AST | None) -> str:
    if node is None:
        return ""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _str_const(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _iter_targets(target: ast.AST) -> Iterator[ast.AST]:
    if isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            yield from _iter_targets(elt)
    elif isinstance(target, ast.Starred):
        yield from _iter_targets(target.value)
    else:
        yield target


def _is_obvious_mock_expr(value: ast.AST | None) -> bool:
    if value is None:
        return False
    if isinstance(value, (ast.Dict, ast.Lambda)):
        return True
    if isinstance(value, ast.Call):
        leaf = _dotted_name(value.func).split(".")[-1]
        return leaf in MOCK_CONSTRUCTORS or leaf == "dict"
    return False


def _is_forbidden_dotted_target(target: str) -> bool:
    parts = target.split(".")
    if "_screen_for_horizon" in parts or "DataAcquisitionService" in parts:
        return True
    if target.endswith(".data_acquisition"):
        return True
    for idx, part in enumerate(parts[:-1]):
        if part == "data_acquisition" and parts[idx + 1] in DATA_ACQUISITION_METHODS:
            return True
    return False


def _kwarg(call: ast.Call, *names: str) -> ast.AST | None:
    for kw in call.keywords:
        if kw.arg in names:
            return kw.value
    return None


def _collect_symbol_aliases(tree: ast.AST) -> tuple[set[str], set[str]]:
    das_names: set[str] = {"DataAcquisitionService"}
    runner_names: set[str] = {"DailyRunner"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                local = alias.asname or alias.name
                if alias.name == "DataAcquisitionService":
                    das_names.add(local)
                elif alias.name == "DailyRunner":
                    runner_names.add(local)
        elif isinstance(node, ast.Assign) and isinstance(node.value, (ast.Name, ast.Attribute)):
            rhs_leaf = _dotted_name(node.value).split(".")[-1]
            if rhs_leaf in das_names or rhs_leaf in runner_names:
                for raw in node.targets:
                    for tgt in _iter_targets(raw):
                        if isinstance(tgt, ast.Name):
                            (das_names if rhs_leaf in das_names else runner_names).add(tgt.id)
    return das_names, runner_names


def _is_named_symbol(dotted: str, names: set[str]) -> bool:
    return bool(dotted) and dotted.split(".")[-1] in names


def _check_attr_op(
    hits: list[tuple[int, str]],
    lineno: int,
    op: str,
    target_arg: ast.AST | None,
    attr_name: str | None,
    value_arg: ast.AST | None,
    das_names: set[str],
    *,
    is_delete: bool = False,
) -> None:
    a0 = _dotted_name(target_arg)
    if attr_name in {"_screen_for_horizon", "DataAcquisitionService"}:
        hits.append((lineno, f"{op}({a0}, {attr_name!r})"))
    elif attr_name == "data_acquisition":
        if is_delete or _is_obvious_mock_expr(value_arg):
            hits.append((lineno, f"{op}({a0}, 'data_acquisition')"))
    elif attr_name in DATA_ACQUISITION_METHODS:
        hits.append((lineno, f"{op}({a0}, {attr_name!r})"))
    elif _is_named_symbol(a0, das_names):
        hits.append((lineno, f"{op}({a0}, {attr_name!r})"))


def scan_source(source: str, filename: str = "<string>") -> list[tuple[int, str]]:
    """Return ``(lineno, description)`` for every direct boundary mock/override in *source*."""
    tree = ast.parse(source, filename=filename)
    das_names, runner_names = _collect_symbol_aliases(tree)
    protected_classes = das_names | runner_names
    hits: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            if node.name == "DataAcquisitionService":
                hits.append((node.lineno, f"redefine class {node.name}"))
            for base in node.bases:
                base_name = _dotted_name(base)
                if _is_named_symbol(base_name, protected_classes):
                    hits.append((node.lineno, f"subclass {node.name}({base_name})"))
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "_screen_for_horizon":
                    hits.append((item.lineno, f"def {node.name}._screen_for_horizon"))
                elif isinstance(item, ast.Assign):
                    for raw in item.targets:
                        for tgt in _iter_targets(raw):
                            if isinstance(tgt, ast.Name) and tgt.id == "_screen_for_horizon":
                                hits.append((item.lineno, f"assign {node.name}._screen_for_horizon"))
                elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name) and item.target.id == "_screen_for_horizon":
                    hits.append((item.lineno, f"assign {node.name}._screen_for_horizon"))

        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = node.value
            for raw in targets:
                for tgt in _iter_targets(raw):
                    if isinstance(tgt, ast.Name) and tgt.id == "DataAcquisitionService":
                        if _is_obvious_mock_expr(value) or (
                            isinstance(value, ast.Name) and value.id not in das_names
                        ):
                            hits.append((node.lineno, f"rebind {tgt.id}"))
                    elif isinstance(tgt, ast.Attribute):
                        dotted = _dotted_name(tgt)
                        owner = _dotted_name(tgt.value)
                        if tgt.attr in {"_screen_for_horizon", "DataAcquisitionService"}:
                            hits.append((node.lineno, f"assign {dotted}"))
                        elif tgt.attr == "data_acquisition" and _is_obvious_mock_expr(value):
                            hits.append((node.lineno, f"assign {dotted} (mock)"))
                        elif tgt.attr in DATA_ACQUISITION_METHODS or _is_named_symbol(owner, das_names):
                            hits.append((node.lineno, f"assign {dotted}"))

        elif isinstance(node, ast.Delete):
            for raw in node.targets:
                for tgt in _iter_targets(raw):
                    if isinstance(tgt, ast.Attribute):
                        dotted = _dotted_name(tgt)
                        owner = _dotted_name(tgt.value)
                        if (
                            tgt.attr in {"_screen_for_horizon", "data_acquisition", "DataAcquisitionService"}
                            or tgt.attr in DATA_ACQUISITION_METHODS
                            or _is_named_symbol(owner, das_names)
                        ):
                            hits.append((node.lineno, f"del {dotted}"))

        elif isinstance(node, ast.Call):
            fn = _dotted_name(node.func)
            args = node.args

            if _is_named_symbol(fn, runner_names):
                da_kw = _kwarg(node, "data_acquisition")
                if _is_obvious_mock_expr(da_kw):
                    hits.append((node.lineno, f"{fn}(..., data_acquisition=<mock>)"))
                for kw in node.keywords:
                    if kw.arg is None and isinstance(kw.value, ast.Dict):
                        for k, v in zip(kw.value.keys, kw.value.values):
                            if _str_const(k) == "data_acquisition" and _is_obvious_mock_expr(v):
                                hits.append((node.lineno, f"{fn}(..., **{{'data_acquisition': <mock>}})"))

            elif fn == "setattr" or fn.endswith(".setattr") or fn.endswith(".__setattr__"):
                target_arg = args[0] if len(args) >= 1 else _kwarg(node, "target")
                name_arg = args[1] if len(args) >= 2 else _kwarg(node, "name")
                value_arg = args[2] if len(args) >= 3 else _kwarg(node, "value")
                s0 = _str_const(target_arg)
                if s0 is not None and _is_forbidden_dotted_target(s0):
                    hits.append((node.lineno, f"{fn}({s0!r})"))
                else:
                    _check_attr_op(
                        hits, node.lineno, fn, target_arg, _str_const(name_arg), value_arg, das_names
                    )

            elif fn == "delattr" or fn.endswith(".delattr") or fn.endswith(".__delattr__"):
                target_arg = args[0] if len(args) >= 1 else _kwarg(node, "target")
                name_arg = args[1] if len(args) >= 2 else _kwarg(node, "name")
                s0 = _str_const(target_arg)
                if s0 is not None and _is_forbidden_dotted_target(s0):
                    hits.append((node.lineno, f"{fn}({s0!r})"))
                else:
                    _check_attr_op(
                        hits, node.lineno, fn, target_arg, _str_const(name_arg), None, das_names, is_delete=True
                    )

            elif fn == "patch" or fn.endswith(".patch"):
                target_arg = args[0] if len(args) >= 1 else _kwarg(node, "target")
                s0 = _str_const(target_arg)
                if s0 is not None and _is_forbidden_dotted_target(s0):
                    hits.append((node.lineno, f"{fn}({s0!r})"))

            elif fn == "patch.object" or fn.endswith(".patch.object"):
                target_arg = args[0] if len(args) >= 1 else _kwarg(node, "target")
                attr_arg = args[1] if len(args) >= 2 else _kwarg(node, "attribute")
                new_arg = args[2] if len(args) >= 3 else _kwarg(node, "new")
                _check_attr_op(
                    hits, node.lineno, fn, target_arg, _str_const(attr_arg), new_arg, das_names
                )

            elif fn == "patch.multiple" or fn.endswith(".patch.multiple"):
                target_arg = args[0] if len(args) >= 1 else _kwarg(node, "target")
                s0 = _str_const(target_arg)
                a0 = _dotted_name(target_arg)
                if s0 is not None and _is_forbidden_dotted_target(s0):
                    hits.append((node.lineno, f"{fn}({s0!r})"))
                elif _is_named_symbol(a0, das_names):
                    hits.append((node.lineno, f"{fn}({a0})"))
                else:
                    for kw in node.keywords:
                        if kw.arg is None:
                            if _is_named_symbol(a0, runner_names) or a0.endswith(".data_acquisition"):
                                hits.append((node.lineno, f"{fn}({a0}, **kwargs)"))
                            continue
                        _check_attr_op(
                            hits, node.lineno, fn, target_arg, kw.arg, kw.value, das_names
                        )

    return hits


def scan_test_tree(tests_dir: Path = TESTS_DIR) -> dict[str, list[tuple[int, str]]]:
    found: dict[str, list[tuple[int, str]]] = {}
    for path in sorted(tests_dir.rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        hits = scan_source(path.read_text(encoding="utf-8"), filename=rel)
        if hits:
            found[rel] = hits
    return found


def test_no_new_direct_boundary_mocks_in_test_suite() -> None:
    """Block any new direct mock/override of DataAcquisitionService or DailyRunner._screen_for_horizon."""
    assert "fetch_all_data" in DATA_ACQUISITION_METHODS
    assert "fetch_missing_prices" in DATA_ACQUISITION_METHODS
    assert all(limit > 0 for limit in LEGACY_BOUNDARY_MOCK_LIMITS.values())

    observed = scan_test_tree(TESTS_DIR)
    errors: list[str] = []

    for rel, hits in sorted(observed.items()):
        limit = LEGACY_BOUNDARY_MOCK_LIMITS.get(rel)
        if limit is None:
            details = "; ".join(f"L{ln}: {desc}" for ln, desc in hits)
            errors.append(
                f"{rel} added {len(hits)} disallowed boundary mock(s) ({details}). "
                "Use RealWireReplay (tests/fixtures/real_payloads/replay.py) instead."
            )
        elif len(hits) > limit:
            details = "; ".join(f"L{ln}: {desc}" for ln, desc in hits)
            errors.append(
                f"{rel} grew from {limit} to {len(hits)} boundary mock(s) ({details}). "
                "Use RealWireReplay instead of adding new boundary mocks."
            )

    for rel, limit in sorted(LEGACY_BOUNDARY_MOCK_LIMITS.items()):
        count = len(observed.get(rel, ()))
        if count < limit:
            errors.append(
                f"{rel} improved from {limit} to {count} boundary mock(s); "
                "lower or remove its entry in LEGACY_BOUNDARY_MOCK_LIMITS so the cap ratchets down."
            )

    assert not errors, "\n".join(errors)


def test_boundary_guard_catches_direct_mock_and_override_forms() -> None:
    bypass_snippets = [
        'monkeypatch.setattr(runner, "_screen_for_horizon", fake)\n',
        'monkeypatch.setattr(runner.data_acquisition, "fetch_all_data", fake)\n',
        'monkeypatch.setattr(runner, "data_acquisition", MagicMock())\n',
        'monkeypatch.setattr(mod, "DataAcquisitionService", FakeService)\n',
        'monkeypatch.setattr("tradingagents.strategies.orchestration.daily_pipeline.DailyRunner._screen_for_horizon", fake)\n',
        'monkeypatch.setattr("tradingagents.strategies.orchestration.data_acquisition.DataAcquisitionService.fetch_all_data", fake)\n',
        'monkeypatch.setattr("tests.data_acquisition.runner.data_acquisition.fetch_all_data", fake)\n',
        'monkeypatch.setattr(target=runner, name="_screen_for_horizon", value=fake)\n',
        'monkeypatch.delattr(runner, "_screen_for_horizon")\n',
        'delattr(DataAcquisitionService, "fetch_all_data")\n',
        'del runner._screen_for_horizon\n',
        'del (runner._screen_for_horizon, other)\n',
        'setattr(runner, "_screen_for_horizon", fake)\n',
        'object.__setattr__(runner.data_acquisition, "fetch_missing_prices", fake)\n',
        'patch("tradingagents.strategies.orchestration.daily_pipeline.DailyRunner._screen_for_horizon", fake)\n',
        'unittest.mock.patch("tradingagents.strategies.orchestration.data_acquisition.DataAcquisitionService.fetch_fred_data", fake)\n',
        'patch("mod.runner.data_acquisition.fetch_all_data", fake)\n',
        'unittest.mock.patch.object(DataAcquisitionService, "fetch_usaspending_data", fake)\n',
        'patch.object(mod, "DataAcquisitionService", FakeService)\n',
        'patch.object(target=runner, attribute="_screen_for_horizon", new=fake)\n',
        'patch.multiple(DataAcquisitionService, fetch_all_data=fake)\n',
        'unittest.mock.patch.multiple(DailyRunner, _screen_for_horizon=fake)\n',
        'patch.multiple("tradingagents.strategies.orchestration.data_acquisition.DataAcquisitionService", fetch_all_data=fake)\n',
        'from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService as DAS\npatch.multiple(DAS, **kw)\n',
        'patch.multiple(runner.data_acquisition, **kw)\n',
        "runner._screen_for_horizon = lambda *a, **k: ([], None, {})\n",
        "runner.data_acquisition.fetch_all_data = lambda *a, **k: {}\n",
        "svc = runner.data_acquisition\nsvc.fetch_all_data = fake\n",
        "runner.data_acquisition = SimpleNamespace(fetch_all_data=lambda *a, **k: {})\n",
        "mod.DataAcquisitionService = FakeService\n",
        "DataAcquisitionService = MagicMock\n",
        "DailyRunner(cohorts, cfg, data_acquisition=MagicMock())\n",
        'DailyRunner(cohorts, cfg, **{"data_acquisition": SimpleNamespace()})\n',
        "from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService as DAS\nDAS.__init__ = fake\n",
        "from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService as DAS\nclass FakeAcq(DAS):\n    pass\n",
        "from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner as DR\nclass FakeRunner(DR):\n    pass\n",
        "class DataAcquisitionService:\n    pass\n",
        "class FakeObj:\n    def _screen_for_horizon(self, *a, **k):\n        return [], None, {}\n",
        "class FakeObj:\n    _screen_for_horizon = lambda *a, **k: ([], None, {})\n",
    ]
    for snippet in bypass_snippets:
        hits = scan_source(snippet)
        assert hits, f"Guard failed to catch snippet: {snippet!r}"


def test_boundary_guard_allows_real_boundary_usage() -> None:
    clean_source = """
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService as DAS

def make_acq(cfg, registry):
    return DAS(cfg, registry=registry)

def test_with_real_helpers(real_acq_fixture):
    acq = make_acq(cfg, registry)
    runner.data_acquisition = acq
    monkeypatch.setattr(runner, "data_acquisition", acq)
    DailyRunner(cohorts, cfg, data_acquisition=acq)
    DailyRunner(cohorts, cfg, data_acquisition=real_acq_fixture)
    DailyRunner(cohorts, cfg, data_acquisition=(bound := DAS(cfg)))
    DailyRunner(cohorts, cfg, data_acquisition=None)

class Harness:
    def __init__(self):
        self.data_acquisition = DataAcquisitionService(cfg, registry=registry)

    def make_runner(self):
        runner.data_acquisition = self.data_acquisition

signals, regime, health = runner._screen_for_horizon(data, "2026-12-08", "3m")
runner.data_acquisition.registry = registry
monkeypatch.setattr(runner.data_acquisition, "registry", registry)
patch.multiple(runner.data_acquisition, registry=registry)
patch.multiple(DailyRunner, _run_candidate_volatility_validation=validate)
patch("tradingagents.strategies.orchestration.data_acquisition.ThreadPoolExecutor", return_value=ex)
monkeypatch.setattr(module_under_test, "some_unrelated_helper", fake)
"""
    assert scan_source(clean_source) == []
    assert scan_source(Path(__file__).read_text(encoding="utf-8"), filename=__file__) == []
