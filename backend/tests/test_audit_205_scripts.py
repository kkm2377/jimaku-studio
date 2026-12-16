"""backend/scripts, backend/tools 의 정적 검사.

앱 코드에서 함수를 지울 때 운영 스크립트가 조용히 깨지는 일을 막습니다.
스크립트를 실행하거나 app 모듈을 import 하지 않고 ast 로만 읽습니다.
AI 패키지가 없는 기본 설치에서도 통과해야 하기 때문입니다.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
APP = BACKEND / "app"
SCRIPT_FILES = sorted(
    path
    for folder in ("scripts", "tools")
    for path in (BACKEND / folder).glob("*.py")
)


def _module_file(module: str) -> Path | None:
    """app.x.y 모듈의 소스 파일 경로를 돌려줍니다. 없으면 None."""
    parts = module.split(".")
    base = BACKEND.joinpath(*parts)
    if base.with_suffix(".py").is_file():
        return base.with_suffix(".py")
    if (base / "__init__.py").is_file():
        return base / "__init__.py"
    return None


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _target_names(target: ast.AST) -> set[str]:
    return {node.id for node in ast.walk(target) if isinstance(node, ast.Name)}


def _top_level_names(tree: ast.Module) -> tuple[set[str], bool]:
    """모듈 최상위 이름 집합과, 이름을 알 수 없는 모듈(와일드카드·__getattr__) 여부."""
    names: set[str] = set()
    dynamic = False

    def visit(body: list[ast.stmt]) -> None:
        nonlocal dynamic
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
                if node.name == "__getattr__":
                    dynamic = True
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    names.update(_target_names(target))
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                names.update(_target_names(node.target))
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if alias.name == "*":
                        dynamic = True
                    else:
                        names.add((alias.asname or alias.name).split(".")[0])
            elif isinstance(node, ast.If):
                visit(node.body)
                visit(node.orelse)
            elif isinstance(node, ast.Try):
                visit(node.body)
                for handler in node.handlers:
                    visit(handler.body)
                visit(node.orelse)
                visit(node.finalbody)
            elif isinstance(node, (ast.For, ast.While, ast.With, ast.AsyncWith)):
                visit(node.body)

    visit(tree.body)
    return names, dynamic


def _app_imports(tree: ast.Module) -> list[tuple[str, str, str]]:
    """(모듈, 이름, 이 스크립트에서 쓰는 이름) 목록. app. 에서 가져오는 것만."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module == "app" or node.module.startswith("app."):
                for alias in node.names:
                    found.append((node.module, alias.name, alias.asname or alias.name))
    return found


def _import_problem(module: str, name: str) -> str | None:
    path = _module_file(module)
    if path is None:
        return f"모듈 {module} 이 없습니다"
    if name == "*":
        return None
    names, dynamic = _top_level_names(_parse(path))
    if name in names or dynamic:
        return None
    # from app.routers import recording 처럼 하위 모듈을 가져오는 경우
    if _module_file(f"{module}.{name}") is not None:
        return None
    return f"{module} 에 {name} 이(가) 없습니다"


def _find_function(module: str, name: str, depth: int = 0) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """name 의 정의를 찾습니다. 다시 내보낸 import 는 한 단계씩 따라갑니다."""
    path = _module_file(module)
    if path is None or depth > 4:
        return None
    tree = _parse(path)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    package = module.rsplit(".", 1)[0] if path.name != "__init__.py" else module
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom):
            continue
        for alias in node.names:
            if (alias.asname or alias.name) != name:
                continue
            if node.level:
                base = package.split(".")
                base = base[: len(base) - (node.level - 1)]
                target = ".".join(base + ([node.module] if node.module else []))
            else:
                target = node.module or ""
            return _find_function(target, alias.name, depth + 1)
    return None


def _accepted_keywords(func: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str] | None:
    """키워드로 넘길 수 있는 인자 이름. **kwargs 가 있으면 None(제한 없음)."""
    args = func.args
    if args.kwarg is not None:
        return None
    return {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}


def _keyword_problems(tree: ast.Module) -> list[str]:
    """app 에서 가져온 함수를 부르는 호출의 키워드 인자가 현재 시그니처에 있는지 봅니다."""
    local_to_def = {}
    for module, name, local in _app_imports(tree):
        func = _find_function(module, name)
        if func is not None:
            local_to_def[local] = func
    problems = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in local_to_def:
            accepted = _accepted_keywords(local_to_def[node.func.id])
            if accepted is None:
                continue
            for kw in node.keywords:
                if kw.arg is not None and kw.arg not in accepted:
                    problems.append(f"{node.func.id}() 에 없는 인자 {kw.arg}= (줄 {node.lineno})")
    return problems


def _settings_fields() -> set[str]:
    tree = _parse(APP / "config.py")
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "Settings":
            names = set()
            for item in node.body:
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    names.add(item.target.id)
                elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    names.add(item.name)
                elif isinstance(item, ast.Assign):
                    for target in item.targets:
                        names.update(_target_names(target))
            return names
    raise AssertionError("config.py 에서 Settings 클래스를 찾지 못했습니다")


def _settings_problems(tree: ast.Module) -> list[str]:
    imported = any(m == "app.config" and n == "settings" for m, n, _ in _app_imports(tree))
    if not imported:
        return []
    fields = _settings_fields()
    problems = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "settings"
            and not node.attr.startswith("_")
            and node.attr not in fields
            # pydantic BaseSettings 가 기본으로 주는 메서드
            and node.attr not in {"model_dump", "model_copy", "model_fields", "model_config"}
        ):
            problems.append(f"settings.{node.attr} 설정이 없습니다 (줄 {node.lineno})")
    return problems


def test_스크립트_파일을_찾는다():
    names = {path.name for path in SCRIPT_FILES}
    assert "live_translation_smoke.py" in names
    assert len(SCRIPT_FILES) >= 10


@pytest.mark.parametrize("path", SCRIPT_FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_스크립트는_문법_오류가_없다(path: Path):
    compile(path.read_text(encoding="utf-8"), str(path), "exec")


@pytest.mark.parametrize("path", SCRIPT_FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_스크립트가_가져오는_app_이름이_실제로_있다(path: Path):
    problems = []
    for module, name, _ in _app_imports(_parse(path)):
        problem = _import_problem(module, name)
        if problem:
            problems.append(problem)
    assert not problems, f"{path.name}: " + "; ".join(problems)


@pytest.mark.parametrize("path", SCRIPT_FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_스크립트가_부르는_함수의_키워드_인자가_현재_시그니처에_있다(path: Path):
    problems = _keyword_problems(_parse(path))
    assert not problems, f"{path.name}: " + "; ".join(problems)


@pytest.mark.parametrize("path", SCRIPT_FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_스크립트가_읽는_settings_필드가_있다(path: Path):
    problems = _settings_problems(_parse(path))
    assert not problems, f"{path.name}: " + "; ".join(problems)


def test_검사기가_없는_이름을_잡는다(tmp_path):
    """검사기 자체의 회귀 테스트. 지워진 이름과 없는 인자를 실제로 잡아야 합니다."""
    tree = ast.parse(
        "from app.services.pipeline import _filter_subtitles_by_vad_removed_name\n"
        "from app.services.pipeline_stages.stt_stage import _should_retry_stt_quality\n"
        "_should_retry_stt_quality({}, overlap_threshold=0.3)\n"
        "from app.config import settings\n"
        "settings.gemini_translation_model\n"
    )
    imports = _app_imports(tree)
    assert _import_problem(*imports[0][:2])
    assert _import_problem(*imports[1][:2]) is None
    assert _keyword_problems(tree)
    assert _settings_problems(tree)
