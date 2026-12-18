"""Mechanical CI guard: zero legacy boundary mocks, 0-SCC package DAG, purity, hygiene, and Python >=3.10.

Enforces permanent architectural invariants via AST inspection (zero hardcoded per-file LOC caps):
1. Zero direct mocks/overrides of ``DataAcquisitionService`` or ``DailyRunner._screen_for_horizon``
   (all 50 bypass forms; ``LEGACY_BOUNDARY_MOCK_LIMITS == {}``; soak adapter allowlist only).
2. Tarjan 0-SCC package acyclicity across ``tradingagents.strategies.*``, root leaf isolation,
   ``orchestration/`` sink rule, ``modules/`` & ``learning/`` purity, and zero deleted-module imports.
3. Functional-core purity (``staging_core.py``, ``portfolio_policy.py``, ``modules/*.py``) and
   100% stdlib-only ``strategies/_io.py``.
4. Persistence/dispatch hygiene in ``daily_pipeline.py`` and Zero-Yahoo live runtime enforcement.
5. Python ``>=3.10`` AST compatibility across ``tradingagents/`` and ``scripts/``.
"""

from __future__ import annotations

import ast
import inspect
import sys
from collections.abc import Iterator
from pathlib import Path

from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = REPO_ROOT / "tests"
PROD_DIR = REPO_ROOT / "tradingagents"
STRATEGIES_DIR = PROD_DIR / "strategies"
SCRIPTS_DIR = REPO_ROOT / "scripts"

DATA_ACQUISITION_METHODS: frozenset[str] = frozenset(
    name for name, obj in inspect.getmembers(DataAcquisitionService) if not name.startswith("__") and callable(obj)
)
MOCK_CONSTRUCTORS: frozenset[str] = frozenset(
    {"Mock", "MagicMock", "AsyncMock", "NonCallableMock", "NonCallableMagicMock", "SimpleNamespace"}
)
LEGACY_BOUNDARY_MOCK_LIMITS: dict[str, int] = {}
SOAK_ADAPTER_ALLOWLIST: frozenset[str] = frozenset({"tests/long_haul/virtual_exchange.py"})

_KNOWN_SUBPACKAGES: frozenset[str] = frozenset(
    {"data_sources", "execution", "state", "modules", "trading", "learning", "metrics", "orchestration", "experiments"}
)
_DELETED_MODULES: tuple[str, ...] = (
    "tradingagents.strategies.experiments", "tradingagents.dashboard",
    "prediction_markets", "finra_query", "finra_schedule",
)
_PURE_FORBIDDEN_IMPORTS: frozenset[str] = frozenset({"sqlite3", "httpx", "yfinance", "os"})
_PY311_FROM_IMPORTS: frozenset[tuple[str, str]] = frozenset(
    {("datetime", "UTC"), ("enum", "StrEnum"), ("typing", "Self"), ("itertools", "batched")}
)


def _dotted_name(node: ast.AST | None) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _str_const(node: ast.AST | None, str_vars: dict[str, str] | None = None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if str_vars is not None:
        if isinstance(node, ast.Name):
            return str_vars.get(node.id)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = _str_const(node.left, str_vars), _str_const(node.right, str_vars)
            if left is not None and right is not None:
                return left + right
        if isinstance(node, ast.JoinedStr):
            parts: list[str] = []
            for val in node.values:
                s = _str_const(val.value if isinstance(val, ast.FormattedValue) else val, str_vars)
                if s is None:
                    return None
                parts.append(s)
            return "".join(parts)
    return None


def _iter_targets(target: ast.AST) -> Iterator[ast.AST]:
    if isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            yield from _iter_targets(elt)
    elif isinstance(target, ast.Starred):
        yield from _iter_targets(target.value)
    else:
        yield target


def _is_obvious_mock_expr(
    value: ast.AST | None,
    mock_vars: set[str] | None = None,
    fake_acq_classes: set[str] | None = None,
) -> bool:
    if isinstance(value, (ast.Dict, ast.Lambda)):
        return True
    if isinstance(value, ast.NamedExpr):
        return _is_obvious_mock_expr(value.value, mock_vars, fake_acq_classes)
    if isinstance(value, ast.Name) and mock_vars is not None and value.id in mock_vars:
        return True
    if isinstance(value, ast.Call):
        leaf = _dotted_name(value.func).split(".")[-1]
        if leaf in MOCK_CONSTRUCTORS or leaf == "dict":
            return True
        if fake_acq_classes is not None and leaf in fake_acq_classes:
            return True
    return False


def _is_forbidden_dotted_target(target: str) -> bool:
    parts = target.split(".")
    if "_screen_for_horizon" in parts or "DataAcquisitionService" in parts or target.endswith(".data_acquisition"):
        return True
    return any(parts[i] == "data_acquisition" and parts[i + 1] in DATA_ACQUISITION_METHODS for i in range(len(parts) - 1))


def _kwarg(call: ast.Call, *names: str) -> ast.AST | None:
    return next((kw.value for kw in call.keywords if kw.arg in names), None)


def _collect_symbol_aliases(tree: ast.AST) -> tuple[set[str], set[str]]:
    das_names, runner_names = {"DataAcquisitionService"}, {"DailyRunner"}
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
                dest = das_names if rhs_leaf in das_names else runner_names
                for raw in node.targets:
                    for tgt in _iter_targets(raw):
                        if isinstance(tgt, ast.Name):
                            dest.add(tgt.id)
    return das_names, runner_names


def _is_named_symbol(dotted: str, names: set[str]) -> bool:
    return bool(dotted) and dotted.split(".")[-1] in names


def _check_attr_op(
    hits: list[tuple[int, str]], lineno: int, op: str,
    target_arg: ast.AST | None, attr_name: str | None, value_arg: ast.AST | None,
    das_names: set[str], *, is_delete: bool = False,
    mock_vars: set[str] | None = None, fake_acq_classes: set[str] | None = None,
) -> None:
    a0 = _dotted_name(target_arg)
    if attr_name in {"_screen_for_horizon", "DataAcquisitionService"} or attr_name in DATA_ACQUISITION_METHODS or _is_named_symbol(a0, das_names):
        hits.append((lineno, f"{op}({a0}, {attr_name!r})"))
    elif attr_name == "data_acquisition" and (is_delete or _is_obvious_mock_expr(value_arg, mock_vars, fake_acq_classes)):
        hits.append((lineno, f"{op}({a0}, 'data_acquisition')"))


def scan_source(source: str, filename: str = "<string>") -> list[tuple[int, str]]:
    """Return ``(lineno, description)`` for every direct boundary mock/override in *source*."""
    tree = ast.parse(source, filename=filename)
    das_names, runner_names = _collect_symbol_aliases(tree)
    protected = das_names | runner_names
    hits: list[tuple[int, str]] = []

    def _record_binding(
        target: ast.AST, value: ast.AST | None,
        mock_vars: set[str], str_vars: dict[str, str], dict_vars: dict[str, ast.Dict],
        fake_acq_classes: set[str],
    ) -> None:
        if not isinstance(target, ast.Name):
            return
        name = target.id
        if _is_obvious_mock_expr(value, mock_vars, fake_acq_classes):
            mock_vars.add(name)
        else:
            mock_vars.discard(name)
        resolved_s = _str_const(value, str_vars)
        if resolved_s is not None:
            str_vars[name] = resolved_s
        else:
            str_vars.pop(name, None)
        if isinstance(value, ast.Dict):
            dict_vars[name] = value
        elif isinstance(value, ast.Name) and value.id in dict_vars:
            dict_vars[name] = dict_vars[value.id]
        else:
            dict_vars.pop(name, None)

    def _visit(
        node: ast.AST,
        mock_vars: set[str], str_vars: dict[str, str], dict_vars: dict[str, ast.Dict],
        fake_acq_classes: set[str],
    ) -> None:
        if isinstance(node, ast.ClassDef):
            is_fake_acq = node.name == "DataAcquisitionService"
            if node.name == "DataAcquisitionService":
                hits.append((node.lineno, f"redefine class {node.name}"))
            for base in node.bases:
                if _is_named_symbol(bn := _dotted_name(base), protected):
                    hits.append((node.lineno, f"subclass {node.name}({bn})"))
                    if _is_named_symbol(bn, das_names):
                        is_fake_acq = True
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if item.name == "_screen_for_horizon":
                        hits.append((item.lineno, f"def {node.name}._screen_for_horizon"))
                    elif item.name in DATA_ACQUISITION_METHODS:
                        hits.append((item.lineno, f"def {node.name}.{item.name}"))
                        is_fake_acq = True
                elif isinstance(item, ast.Assign):
                    for raw in item.targets:
                        for tgt in _iter_targets(raw):
                            if isinstance(tgt, ast.Name):
                                if tgt.id == "_screen_for_horizon":
                                    hits.append((item.lineno, f"assign {node.name}._screen_for_horizon"))
                                elif tgt.id in DATA_ACQUISITION_METHODS:
                                    hits.append((item.lineno, f"assign {node.name}.{tgt.id}"))
                                    is_fake_acq = True
                elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    if item.target.id == "_screen_for_horizon":
                        hits.append((item.lineno, f"assign {node.name}._screen_for_horizon"))
                    elif item.target.id in DATA_ACQUISITION_METHODS:
                        hits.append((item.lineno, f"assign {node.name}.{item.target.id}"))
                        is_fake_acq = True
            if is_fake_acq:
                fake_acq_classes.add(node.name)
            c_mock, c_str, c_dict, c_cls = set(mock_vars), dict(str_vars), dict(dict_vars), set(fake_acq_classes)
            for child in ast.iter_child_nodes(node):
                _visit(child, c_mock, c_str, c_dict, c_cls)
            return

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            f_mock, f_str, f_dict, f_cls = set(mock_vars), dict(str_vars), dict(dict_vars), set(fake_acq_classes)
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                f_mock.discard(arg.arg)
                f_str.pop(arg.arg, None)
                f_dict.pop(arg.arg, None)
            if node.args.vararg:
                f_mock.discard(node.args.vararg.arg)
            if node.args.kwarg:
                f_mock.discard(node.args.kwarg.arg)
            for child in ast.iter_child_nodes(node):
                _visit(child, f_mock, f_str, f_dict, f_cls)
            return

        if isinstance(node, ast.NamedExpr):
            _visit(node.value, mock_vars, str_vars, dict_vars, fake_acq_classes)
            _record_binding(node.target, node.value, mock_vars, str_vars, dict_vars, fake_acq_classes)
            return

        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            if node.value is not None:
                _visit(node.value, mock_vars, str_vars, dict_vars, fake_acq_classes)
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for raw in targets:
                for tgt in _iter_targets(raw):
                    if isinstance(tgt, ast.Name):
                        if tgt.id == "DataAcquisitionService":
                            if _is_obvious_mock_expr(node.value, mock_vars, fake_acq_classes) or (isinstance(node.value, ast.Name) and node.value.id not in das_names):
                                hits.append((node.lineno, f"rebind {tgt.id}"))
                        _record_binding(tgt, node.value, mock_vars, str_vars, dict_vars, fake_acq_classes)
                    elif isinstance(tgt, ast.Attribute):
                        dotted, owner = _dotted_name(tgt), _dotted_name(tgt.value)
                        if tgt.attr in {"_screen_for_horizon", "DataAcquisitionService"} or tgt.attr in DATA_ACQUISITION_METHODS or _is_named_symbol(owner, das_names):
                            hits.append((node.lineno, f"assign {dotted}"))
                        elif tgt.attr == "data_acquisition" and _is_obvious_mock_expr(node.value, mock_vars, fake_acq_classes):
                            hits.append((node.lineno, f"assign {dotted} (mock)"))
            return

        if isinstance(node, ast.Delete):
            for raw in node.targets:
                for tgt in _iter_targets(raw):
                    if isinstance(tgt, ast.Attribute) and (
                        tgt.attr in {"_screen_for_horizon", "data_acquisition", "DataAcquisitionService"}
                        or tgt.attr in DATA_ACQUISITION_METHODS
                        or _is_named_symbol(_dotted_name(tgt.value), das_names)
                    ):
                        hits.append((node.lineno, f"del {_dotted_name(tgt)}"))
            return

        if isinstance(node, ast.Call):
            fn, args = _dotted_name(node.func), node.args
            if _is_named_symbol(fn, runner_names):
                if _is_obvious_mock_expr(_kwarg(node, "data_acquisition"), mock_vars, fake_acq_classes):
                    hits.append((node.lineno, f"{fn}(..., data_acquisition=<mock>)"))
                for kw in node.keywords:
                    if kw.arg is None:
                        kw_dict = kw.value if isinstance(kw.value, ast.Dict) else (
                            dict_vars.get(kw.value.id) if isinstance(kw.value, ast.Name) else None
                        )
                        if kw_dict is not None:
                            for k, v in zip(kw_dict.keys, kw_dict.values):
                                if _str_const(k, str_vars) == "data_acquisition" and _is_obvious_mock_expr(v, mock_vars, fake_acq_classes):
                                    hits.append((node.lineno, f"{fn}(..., **{{'data_acquisition': <mock>}})"))
            elif fn == "setattr" or fn.endswith((".setattr", ".__setattr__")):
                t0 = args[0] if len(args) >= 1 else _kwarg(node, "target")
                n0 = args[1] if len(args) >= 2 else _kwarg(node, "name")
                v0 = args[2] if len(args) >= 3 else _kwarg(node, "value")
                if (s0 := _str_const(t0, str_vars)) is not None and _is_forbidden_dotted_target(s0):
                    hits.append((node.lineno, f"{fn}({s0!r})"))
                else:
                    _check_attr_op(
                        hits, node.lineno, fn, t0, _str_const(n0, str_vars), v0, das_names,
                        mock_vars=mock_vars, fake_acq_classes=fake_acq_classes,
                    )
            elif fn == "delattr" or fn.endswith((".delattr", ".__delattr__")):
                t0 = args[0] if len(args) >= 1 else _kwarg(node, "target")
                n0 = args[1] if len(args) >= 2 else _kwarg(node, "name")
                if (s0 := _str_const(t0, str_vars)) is not None and _is_forbidden_dotted_target(s0):
                    hits.append((node.lineno, f"{fn}({s0!r})"))
                else:
                    _check_attr_op(
                        hits, node.lineno, fn, t0, _str_const(n0, str_vars), None, das_names,
                        is_delete=True, mock_vars=mock_vars, fake_acq_classes=fake_acq_classes,
                    )
            elif fn == "patch" or fn.endswith(".patch"):
                s0 = _str_const(args[0] if len(args) >= 1 else _kwarg(node, "target"), str_vars)
                if s0 is not None and _is_forbidden_dotted_target(s0):
                    hits.append((node.lineno, f"{fn}({s0!r})"))
            elif fn == "patch.object" or fn.endswith(".patch.object"):
                t0 = args[0] if len(args) >= 1 else _kwarg(node, "target")
                a1 = args[1] if len(args) >= 2 else _kwarg(node, "attribute")
                v2 = args[2] if len(args) >= 3 else _kwarg(node, "new")
                _check_attr_op(
                    hits, node.lineno, fn, t0, _str_const(a1, str_vars), v2, das_names,
                    mock_vars=mock_vars, fake_acq_classes=fake_acq_classes,
                )
            elif fn == "patch.multiple" or fn.endswith(".patch.multiple"):
                t0 = args[0] if len(args) >= 1 else _kwarg(node, "target")
                s0, a0 = _str_const(t0, str_vars), _dotted_name(t0)
                if s0 is not None and _is_forbidden_dotted_target(s0):
                    hits.append((node.lineno, f"{fn}({s0!r})"))
                elif _is_named_symbol(a0, das_names):
                    hits.append((node.lineno, f"{fn}({a0})"))
                else:
                    for kw in node.keywords:
                        if kw.arg is None:
                            if _is_named_symbol(a0, runner_names) or a0.endswith(".data_acquisition"):
                                hits.append((node.lineno, f"{fn}({a0}, **kwargs)"))
                        else:
                            _check_attr_op(
                                hits, node.lineno, fn, t0, kw.arg, kw.value, das_names,
                                mock_vars=mock_vars, fake_acq_classes=fake_acq_classes,
                            )

        for child in ast.iter_child_nodes(node):
            _visit(child, mock_vars, str_vars, dict_vars, fake_acq_classes)

    _visit(tree, set(), {}, {}, set())
    return hits


def scan_test_tree(tests_dir: Path = TESTS_DIR) -> dict[str, list[tuple[int, str]]]:
    found: dict[str, list[tuple[int, str]]] = {}
    for path in sorted(tests_dir.rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if hits := scan_source(path.read_text(encoding="utf-8"), filename=rel):
            found[rel] = hits
    return found


def _iter_resolved_imports(path: Path, tree: ast.AST) -> Iterator[tuple[int, str]]:
    """Yield ``(lineno, module_or_symbol_path)`` resolving relative imports against ``REPO_ROOT``."""
    rel_parts = list(path.relative_to(REPO_ROOT).with_suffix("").parts)
    if rel_parts and rel_parts[-1] == "__init__":
        rel_parts = rel_parts[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level:
                pkg = rel_parts if path.name == "__init__.py" else rel_parts[:-1]
                up = node.level - 1
                base = pkg[: len(pkg) - up] if up else pkg
                full = ".".join(base + ([mod] if mod else []))
            else:
                full = mod
            if full:
                yield node.lineno, full
            for alias in node.names:
                if alias.name != "*":
                    yield node.lineno, f"{full}.{alias.name}" if full else alias.name


def tarjan_sccs(graph: dict[str, set[str]]) -> list[list[str]]:
    """Return strongly connected components of a directed graph via Tarjan's algorithm."""
    index, indices, lowlink, stack, on_stack, sccs = 0, {}, {}, [], set(), []

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(graph.get(v, ())):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(sorted(comp))

    for node in sorted(graph):
        if node not in indices:
            strongconnect(node)
    return sccs


def scan_py311_compat(source: str, filename: str = "<string>") -> list[tuple[int, str]]:
    """Return ``(lineno, reason)`` for Python 3.11+ syntax or stdlib symbols (Python 3.10-safe)."""
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return [(exc.lineno or 1, f"syntax error on Python {sys.version_info[:2]}: {exc.msg}")]
    try_star = getattr(ast, "TryStar", None)
    mod_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod_aliases[alias.asname or alias.name] = alias.name
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if try_star is not None and isinstance(node, try_star):
            hits.append((node.lineno, "except* (Python 3.11+)"))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "tomllib" or alias.name.startswith("tomllib."):
                    hits.append((node.lineno, f"import {alias.name}"))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "tomllib" or mod.startswith("tomllib."):
                hits.append((node.lineno, f"from {mod} import ..."))
            for alias in node.names:
                if (mod, alias.name) in _PY311_FROM_IMPORTS:
                    hits.append((node.lineno, f"from {mod} import {alias.name}"))
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            canonical_mod = mod_aliases.get(node.value.id, node.value.id)
            pair = (canonical_mod, node.attr)
            if pair in _PY311_FROM_IMPORTS:
                hits.append((node.lineno, f"{node.value.id}.{node.attr} ({pair[0]}.{pair[1]})"))
    return hits


def scan_wall_clock_calls(source: str, filename: str = "<string>") -> list[tuple[int, str]]:
    """Return ``(lineno, reason)`` for ambient wall-clock calls (datetime.now/utcnow/today, date.today)."""
    tree = ast.parse(source, filename=filename)
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            owner = _dotted_name(node.func.value).split(".")[-1]
            attr = node.func.attr
            if owner == "datetime" and attr in {"now", "utcnow", "today"}:
                hits.append((node.lineno, f"datetime.{attr}()"))
            elif owner == "date" and attr == "today":
                hits.append((node.lineno, "date.today()"))
    return hits


def test_no_new_direct_boundary_mocks_in_test_suite() -> None:
    """Enforce zero non-soak boundary mocks (LEGACY_BOUNDARY_MOCK_LIMITS == {})."""
    assert "fetch_all_data" in DATA_ACQUISITION_METHODS
    assert LEGACY_BOUNDARY_MOCK_LIMITS == {}
    errors = [
        f"{rel} has {len(hits)} disallowed boundary mock(s) ({'; '.join(f'L{ln}: {d}' for ln, d in hits)})."
        for rel, hits in sorted(scan_test_tree(TESTS_DIR).items())
        if rel not in SOAK_ADAPTER_ALLOWLIST
    ]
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
        'object.__setattr__(runner.data_acquisition, "fetch_all_data", fake)\n',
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
        # IR-M3 hardened bypasses: local mock variables, non-allowlisted ClassDef defining
        # DATA_ACQUISITION_METHODS, and string-variable attribute names.
        "fake = MagicMock()\nDailyRunner(cohorts, cfg, data_acquisition=fake)\n",
        'fake = SimpleNamespace(fetch_all_data=lambda *a, **k: {})\nmonkeypatch.setattr(runner, "data_acquisition", fake)\n',
        "fake = {}\nrunner.data_acquisition = fake\n",
        "fake = MagicMock()\nalias = fake\nDailyRunner(cohorts, cfg, data_acquisition=alias)\n",
        'fake = MagicMock()\nkw = {"data_acquisition": fake}\nDailyRunner(cohorts, cfg, **kw)\n',
        "class FakeAcq:\n    def fetch_all_data(self, *a, **k):\n        return {}\n",
        "class FakeAcq:\n    fetch_finnhub_data = lambda self, *a, **k: {}\n",
        'attr = "_screen_for_horizon"\nmonkeypatch.setattr(runner, attr, fake)\n',
        'attr = "fetch_all_data"\nmonkeypatch.setattr(runner.data_acquisition, attr, fake)\n',
        'attr = "data_" + "acquisition"\nfake = MagicMock()\nmonkeypatch.setattr(runner, attr, fake)\n',
        'target = "tradingagents.strategies.orchestration.daily_pipeline.DailyRunner._screen_for_horizon"\npatch(target, fake)\n',
    ]
    assert len(bypass_snippets) == 50
    for snippet in bypass_snippets:
        assert scan_source(snippet), f"Guard failed to catch snippet: {snippet!r}"


def test_boundary_guard_allows_real_boundary_usage() -> None:
    clean_source = """
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService as DAS
def make_acq(cfg, registry): return DAS(cfg, registry=registry)
def test_with_real_helpers(real_acq_fixture):
    acq = make_acq(cfg, registry)
    runner.data_acquisition = acq
    monkeypatch.setattr(runner, "data_acquisition", acq)
    DailyRunner(cohorts, cfg, data_acquisition=acq)
    DailyRunner(cohorts, cfg, data_acquisition=real_acq_fixture)
    DailyRunner(cohorts, cfg, data_acquisition=(bound := DAS(cfg)))
    DailyRunner(cohorts, cfg, data_acquisition=None)
class Harness:
    def __init__(self): self.data_acquisition = DataAcquisitionService(cfg, registry=registry)
    def make_runner(self): runner.data_acquisition = self.data_acquisition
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


def test_strategies_package_dag_is_0_scc_and_respects_layer_sinks() -> None:
    """Tarjan 0-SCC package acyclicity, root leaf, orchestration sink, and deleted-module guard."""
    assert [c for c in tarjan_sccs({"a": {"b"}, "b": {"a"}, "c": set()}) if len(c) >= 2] == [["a", "b"]]
    subpkg_dirs = {p.name for p in STRATEGIES_DIR.iterdir() if p.is_dir() and not p.name.startswith("__")}
    subpkgs = _KNOWN_SUBPACKAGES | subpkg_dirs
    edges: dict[str, set[str]] = {"(root)": set(), **{p: set() for p in subpkg_dirs}}
    for path in sorted(STRATEGIES_DIR.rglob("*.py")):
        rel = path.relative_to(STRATEGIES_DIR)
        src = "(root)" if len(rel.parts) == 1 else rel.parts[0]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for _ln, target in _iter_resolved_imports(path, tree):
            if target.startswith("tradingagents.strategies."):
                first = target[len("tradingagents.strategies."):].split(".")[0]
                dst = first if first in subpkgs else "(root)"
                if dst != src:
                    edges.setdefault(src, set()).add(dst)

    assert [scc for scc in tarjan_sccs(edges) if len(scc) >= 2] == [], f"Package import cycles: {edges}"
    assert edges["(root)"] == set(), f"strategies/(root) outbound edges: {edges['(root)']}"
    forbidden_leaf_deps = {"orchestration", "state", "execution", "trading", "metrics", "experiments"}
    for leaf_pkg in ("modules", "learning"):
        assert not (bad := edges.get(leaf_pkg, set()) & forbidden_leaf_deps), f"{leaf_pkg}/ imports {sorted(bad)}"

    orch_inbound, deleted_hits = [], []
    for base in (PROD_DIR, SCRIPTS_DIR):
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            for ln, target in _iter_resolved_imports(path, tree):
                if (
                    base == PROD_DIR and not rel.startswith("tradingagents/strategies/orchestration/")
                    and rel != "tradingagents/cli.py"
                    and (target == "tradingagents.strategies.orchestration" or target.startswith("tradingagents.strategies.orchestration."))
                ):
                    orch_inbound.append(f"{rel}:{ln} -> {target}")
                for dead in _DELETED_MODULES:
                    if dead in target.split(".") or target == dead or target.startswith(dead + "."):
                        deleted_hits.append(f"{rel}:{ln} -> {target}")
    assert orch_inbound == [], f"Disallowed inbound imports to orchestration/: {orch_inbound}"
    assert deleted_hits == [], f"Imports of deleted modules: {deleted_hits}"


def test_functional_core_purity_and_stdlib_only_io_leaf() -> None:
    """Pure modules never import I/O/env/wall-clock; strategies/_io.py is 100% stdlib-only."""
    for bad_clock in (
        "from datetime import datetime\nx = datetime.now()\n",
        "from datetime import datetime\nx = datetime.utcnow()\n",
        "from datetime import date\nx = date.today()\n",
        "import datetime as dt\nx = dt.date.today()\n",
        "import datetime as dt\nx = dt.datetime.utcnow()\n",
    ):
        assert scan_wall_clock_calls(bad_clock), f"Wall-clock guard missed: {bad_clock!r}"

    pure_paths = [
        STRATEGIES_DIR / "orchestration" / "staging_core.py",
        STRATEGIES_DIR / "trading" / "portfolio_policy.py",
        *sorted((STRATEGIES_DIR / "modules").glob("*.py")),
    ]
    violations: list[str] = []
    for path in pure_paths:
        rel = path.relative_to(REPO_ROOT).as_posix()
        src_text = path.read_text(encoding="utf-8")
        tree = ast.parse(src_text, filename=rel)
        for ln, target in _iter_resolved_imports(path, tree):
            if target.split(".")[0] in _PURE_FORBIDDEN_IMPORTS:
                violations.append(f"{rel}:{ln} imports forbidden {target}")
        for ln, reason in scan_wall_clock_calls(src_text, filename=rel):
            violations.append(f"{rel}:{ln} calls {reason}")
    assert violations == [], "Functional-core purity violations:\n" + "\n".join(violations)

    io_path = STRATEGIES_DIR / "_io.py"
    io_tree = ast.parse(io_path.read_text(encoding="utf-8"), filename=str(io_path))
    non_stdlib = [
        f"L{ln}: {t}" for ln, t in _iter_resolved_imports(io_path, io_tree)
        if t.split(".")[0] not in sys.stdlib_module_names
    ]
    assert non_stdlib == [], f"strategies/_io.py must be stdlib-only, found: {non_stdlib}"


def test_pipeline_persistence_dispatch_and_zero_yahoo_hygiene() -> None:
    """daily_pipeline has 0 raw SQL/inspect.signature shims; live runtime has 0 yfinance imports."""
    dp_path = STRATEGIES_DIR / "orchestration" / "daily_pipeline.py"
    dp_tree = ast.parse(dp_path.read_text(encoding="utf-8"), filename=str(dp_path))
    raw_sql = [n.lineno for n in ast.walk(dp_tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "execute"]
    sig_shims = [
        n.lineno for n in ast.walk(dp_tree)
        if (isinstance(n, ast.Attribute) and n.attr == "signature") or (isinstance(n, ast.Name) and n.id == "_accepts_kwarg")
    ]
    assert raw_sql == [], f"daily_pipeline.py raw .execute(): lines {raw_sql}"
    assert sig_shims == [], f"daily_pipeline.py inspect.signature/_accepts_kwarg: lines {sig_shims}"

    yf_hits: list[str] = []
    for base in (PROD_DIR, SCRIPTS_DIR):
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel == "tradingagents/strategies/data_sources/yfinance_source.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            for ln, target in _iter_resolved_imports(path, tree):
                parts = target.split(".")
                if "yfinance" in parts or ("yfinance_source" in parts and rel != "tradingagents/strategies/data_sources/__init__.py"):
                    yf_hits.append(f"{rel}:{ln} -> {target}")
    assert yf_hits == [], "Zero-Yahoo live runtime violation:\n" + "\n".join(yf_hits)


def test_python_310_compatibility_across_production_and_scripts() -> None:
    """Block Python 3.11+ syntax and stdlib symbols across tradingagents/ and scripts/."""
    for snippet in (
        "from datetime import UTC\n", "import datetime\nx = datetime.UTC\n",
        "import datetime as dt\nx = dt.UTC\n",
        "import enum as e\nclass X(e.StrEnum): pass\n",
        "import typing as t\ndef f(self) -> t.Self: ...\n",
        "import itertools as it\nx = it.batched([1, 2], 1)\n",
        "from enum import StrEnum\n",
        "from typing import Self\n", "import tomllib\n", "import tomllib as tl\n",
        "from itertools import batched\n",
        "try:\n    pass\nexcept* ValueError:\n    pass\n",
    ):
        assert scan_py311_compat(snippet), f"3.10 guard missed: {snippet!r}"

    violations = [
        f"{path.relative_to(REPO_ROOT).as_posix()}:{ln}: {reason}"
        for base in (PROD_DIR, SCRIPTS_DIR)
        for path in sorted(base.rglob("*.py"))
        for ln, reason in scan_py311_compat(path.read_text(encoding="utf-8"), filename=str(path))
    ]
    assert violations == [], "Python 3.11+ syntax/symbols found:\n" + "\n".join(violations)
