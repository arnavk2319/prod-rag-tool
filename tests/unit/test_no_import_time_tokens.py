"""Guard: tokens expire after 900 s, so tests must mint them at call time, never at import."""

import ast
from pathlib import Path

MINTERS = {"bearer", "token", "issue_token"}
TESTS = Path(__file__).resolve().parents[1]
HELPERS = TESTS / "auth_helpers.py"


def _name(call: ast.Call) -> str | None:
    f = call.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None


def _minting_calls(nodes: list[ast.AST]) -> list[ast.Call]:
    return [
        c for n in nodes for c in ast.walk(n) if isinstance(c, ast.Call) and _name(c) in MINTERS
    ]


def _import_time_nodes(tree: ast.Module) -> list[ast.AST]:
    """Import-time code: module and class bodies, decorators, default args."""
    out: list[ast.AST] = []

    def visit(body: list[ast.stmt]) -> None:
        for st in body:
            if isinstance(st, ast.FunctionDef | ast.AsyncFunctionDef):
                out.extend(st.decorator_list)
                out.extend(st.args.defaults)
                out.extend(d for d in st.args.kw_defaults if d is not None)
            elif isinstance(st, ast.ClassDef):
                out.extend(st.decorator_list)
                out.extend(st.bases)
                visit(st.body)
            else:
                out.append(st)

    visit(tree.body)
    return out


def offenders(source: str) -> list[int]:
    return [c.lineno for c in _minting_calls(_import_time_nodes(ast.parse(source)))]


def test_no_test_module_mints_tokens_at_import_time() -> None:
    bad = []
    for path in sorted(TESTS.rglob("*.py")):
        if path == HELPERS or path == Path(__file__).resolve():
            continue
        bad += [f"{path.relative_to(TESTS)}:{n}" for n in offenders(path.read_text())]
    assert not bad, "import-time token minting (expires after 900 s): " + ", ".join(bad)


def test_guard_detects_the_bad_patterns() -> None:
    assert offenders("V = bearer('viewer')\n")
    assert offenders("H = {'a': bearer('x')}\n")
    assert offenders("def f(h=bearer('x')): pass\n")
    assert offenders("class C:\n    T = token('x')\n")
    assert offenders(
        "import pytest\n@pytest.mark.parametrize('h', [bearer('x')])\ndef t(h): pass\n"
    )
    assert not offenders("def f():\n    return bearer('x')\n")
