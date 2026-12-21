"""Deterministic, zero-LLM repository auto-detector for Desknit Quick Actions."""

from __future__ import annotations

import json
import re
import shlex
import tomllib
from pathlib import Path
from typing import Any

import yaml

from backend.config import VALID_ACTION_CATEGORIES

_COMPOSE_FILENAMES = (
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yml",
    "compose.yaml",
)
_LOCKFILE_PM_ORDER = (
    ("pnpm-lock.yaml", "pnpm"),
    ("yarn.lock", "yarn"),
    ("bun.lockb", "bun"),
    ("bun.lock", "bun"),
)
_STANDARD_NODE_SCRIPTS = ("dev", "start", "preview", "build", "test", "lint")
_FRONTEND_DEPS = {"react", "vite", "next", "vue", "svelte", "astro", "@angular/core"}
_BACKEND_DEPS = {"express", "fastify", "@nestjs/core", "koa", "hono"}
_VENV_PYTHON_CANDIDATES = (
    (".venv", "bin", "python"),
    (".venv", "Scripts", "python.exe"),
    ("venv", "bin", "python"),
    ("venv", "Scripts", "python.exe"),
)
_ASGI_APP_CANDIDATES = (
    (("backend", "main.py"), "backend.main:app"),
    (("app", "main.py"), "app.main:app"),
    (("src", "main.py"), "src.main:app"),
    (("main.py",), "main:app"),
)
_MAKE_TARGET_RE = re.compile(r"^([a-zA-Z0-9_.-]+)\s*:(?!=)")
_COMMON_MAKE_TARGETS = {
    "dev",
    "run",
    "start",
    "serve",
    "build",
    "test",
    "lint",
    "format",
    "seed",
    "up",
    "down",
    "clean",
}
_LONG_RUNNING_MAKE_TARGETS = {"dev", "run", "start", "serve", "up", "watch"}
_SEED_EXTENSIONS = {".py", ".js", ".ts", ".sh"}
_IGNORED_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__"}
_DEP_NAME_SPLIT_RE = re.compile(r"[<>=!~;\[\s@]")


def _add_tag(tags: list[str], tag: str) -> None:
    if tag not in tags:
        tags.append(tag)


def _quote_if_spaces(value: str) -> str:
    return f'"{value}"' if any(ch.isspace() for ch in value) else value


def _make_action(
    *,
    name: str,
    category: str,
    start_cmd: str,
    cwd: str,
    source: str,
    stop_cmd: str | None = None,
    is_one_shot: bool = False,
) -> dict[str, Any]:
    if category not in VALID_ACTION_CATEGORIES:
        raise ValueError(f"Unsupported action category: {category!r}")
    return {
        "name": name,
        "category": category,
        "start_cmd": start_cmd,
        "stop_cmd": stop_cmd,
        "cwd": cwd,
        "env_vars": {},
        "status_cmd": None,
        "is_one_shot": is_one_shot,
        "source": source,
        "selected": True,
    }


def _detect_python_executable(root: Path) -> str:
    for parts in _VENV_PYTHON_CANDIDATES:
        candidate = root.joinpath(*parts)
        if candidate.is_file():
            return _quote_if_spaces(str(candidate.relative_to(root)))
    return "python"


def _normalize_dep_name(spec: str) -> str | None:
    cleaned = spec.strip()
    if not cleaned or cleaned.startswith("#") or cleaned.startswith("-"):
        return None
    name = _DEP_NAME_SPLIT_RE.split(cleaned, maxsplit=1)[0].strip().lower()
    return name.replace("_", "-") if name else None


def _detect_docker_compose(
    root: Path,
    tags: list[str],
    actions: list[dict[str, Any]],
) -> None:
    compose_path = next(
        (root / name for name in _COMPOSE_FILENAMES if (root / name).is_file()),
        None,
    )
    if compose_path is None:
        return

    try:
        raw = compose_path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw)
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return

    if not isinstance(data, dict):
        return

    source = compose_path.name
    cwd = str(root)
    _add_tag(tags, "docker-compose")
    actions.append(
        _make_action(
            name="Docker Compose Up",
            category="container",
            start_cmd="docker compose up",
            stop_cmd="docker compose down",
            cwd=cwd,
            source=source,
            is_one_shot=False,
        )
    )

    services = data.get("services")
    if not isinstance(services, dict):
        return

    for service_name in services:
        service = str(service_name).strip()
        if not service:
            continue
        quoted = shlex.quote(service)
        actions.append(
            _make_action(
                name=f"Docker: {service}",
                category="container",
                start_cmd=f"docker compose up {quoted}",
                stop_cmd=f"docker compose stop {quoted}",
                cwd=cwd,
                source=source,
                is_one_shot=False,
            )
        )


def _detect_package_manager(root: Path) -> str:
    for lockfile, manager in _LOCKFILE_PM_ORDER:
        if (root / lockfile).is_file():
            return manager
    return "npm"


def _infer_node_dev_category(data: dict[str, Any]) -> str:
    deps: set[str] = set()
    for field in ("dependencies", "devDependencies"):
        section = data.get(field)
        if isinstance(section, dict):
            deps.update(str(name).lower() for name in section)

    if deps & _FRONTEND_DEPS:
        return "frontend"
    if deps & _BACKEND_DEPS:
        return "backend"
    return "frontend"


def _detect_node(
    root: Path,
    tags: list[str],
    actions: list[dict[str, Any]],
) -> None:
    package_json = root / "package.json"
    if not package_json.is_file():
        return

    try:
        data = json.loads(package_json.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return

    if not isinstance(data, dict):
        return

    pm = _detect_package_manager(root)
    _add_tag(tags, f"node:{pm}")

    scripts = data.get("scripts")
    if not isinstance(scripts, dict):
        return

    selected_names: list[str] = [
        name for name in _STANDARD_NODE_SCRIPTS if name in scripts
    ]
    for name in scripts:
        name_str = str(name)
        if "seed" in name_str.lower() and name_str not in selected_names:
            selected_names.append(name_str)

    dev_category = _infer_node_dev_category(data)
    cwd = str(root)

    for script_name in selected_names:
        lower = script_name.lower()
        if script_name in {"dev", "start"}:
            category = dev_category
            is_one_shot = False
        elif script_name == "preview":
            category = "preview"
            is_one_shot = False
        elif script_name == "test":
            category = "tests"
            is_one_shot = True
        elif "seed" in lower:
            category = "seeder"
            is_one_shot = True
        else:
            category = "custom"
            is_one_shot = True

        actions.append(
            _make_action(
                name=f"Node: {script_name}",
                category=category,
                start_cmd=f"{pm} run {shlex.quote(script_name)}",
                cwd=cwd,
                source="package.json",
                is_one_shot=is_one_shot,
            )
        )


def _collect_pyproject_deps(pyproject_path: Path) -> set[str] | None:
    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None

    deps: set[str] = set()

    project = data.get("project")
    if isinstance(project, dict):
        proj_deps = project.get("dependencies")
        if isinstance(proj_deps, list):
            for item in proj_deps:
                if isinstance(item, str) and (name := _normalize_dep_name(item)):
                    deps.add(name)

        optional = project.get("optional-dependencies")
        if isinstance(optional, dict):
            for group in optional.values():
                if isinstance(group, list):
                    for item in group:
                        if isinstance(item, str) and (name := _normalize_dep_name(item)):
                            deps.add(name)

    tool = data.get("tool")
    if isinstance(tool, dict):
        poetry = tool.get("poetry")
        if isinstance(poetry, dict):
            poetry_deps = poetry.get("dependencies")
            if isinstance(poetry_deps, dict):
                for key in poetry_deps:
                    if name := _normalize_dep_name(str(key)):
                        deps.add(name)

    return deps


def _collect_requirements_deps(requirements_path: Path) -> set[str] | None:
    try:
        lines = requirements_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None

    deps: set[str] = set()

    for line in lines:
        cleaned = line.split("#", maxsplit=1)[0]
        if name := _normalize_dep_name(cleaned):
            deps.add(name)
    return deps


def _locate_asgi_app(root: Path) -> str:
    for parts, target in _ASGI_APP_CANDIDATES:
        if root.joinpath(*parts).is_file():
            return target
    return "main:app"


def _detect_python(
    root: Path,
    py: str,
    tags: list[str],
    actions: list[dict[str, Any]],
) -> None:
    pyproject_path = root / "pyproject.toml"
    requirements_path = root / "requirements.txt"
    manage_py = root / "manage.py"

    has_pyproject = pyproject_path.is_file()
    has_requirements = requirements_path.is_file()
    has_manage_py = manage_py.is_file()

    if not (has_pyproject or has_requirements or has_manage_py):
        return

    deps: set[str] = set()
    has_valid_pyproject = False
    has_valid_requirements = False

    if has_pyproject:
        pyproject_deps = _collect_pyproject_deps(pyproject_path)
        if pyproject_deps is not None:
            deps |= pyproject_deps
            has_valid_pyproject = True
    if has_requirements:
        requirements_deps = _collect_requirements_deps(requirements_path)
        if requirements_deps is not None:
            deps |= requirements_deps
            has_valid_requirements = True

    if not (has_valid_pyproject or has_valid_requirements or has_manage_py):
        return

    source = (
        "pyproject.toml"
        if has_valid_pyproject
        else "requirements.txt"
        if has_valid_requirements
        else "manage.py"
    )
    cwd = str(root)
    _add_tag(tags, "python")

    if "fastapi" in deps or "uvicorn" in deps:
        app_target = _locate_asgi_app(root)
        actions.append(
            _make_action(
                name="Backend: FastAPI",
                category="backend",
                start_cmd=f"{py} -m uvicorn {app_target} --reload",
                cwd=cwd,
                source=source,
                is_one_shot=False,
            )
        )

    if "django" in deps or has_manage_py:
        actions.append(
            _make_action(
                name="Backend: Django",
                category="backend",
                start_cmd=f"{py} manage.py runserver",
                cwd=cwd,
                source=source,
                is_one_shot=False,
            )
        )

    if "flask" in deps:
        actions.append(
            _make_action(
                name="Backend: Flask",
                category="backend",
                start_cmd=f"{py} -m flask run --reload",
                cwd=cwd,
                source=source,
                is_one_shot=False,
            )
        )

    if "pytest" in deps or (root / "tests").is_dir():
        actions.append(
            _make_action(
                name="Tests: pytest",
                category="tests",
                start_cmd=f"{py} -m pytest",
                cwd=cwd,
                source=source,
                is_one_shot=True,
            )
        )


def _detect_makefile(
    root: Path,
    tags: list[str],
    actions: list[dict[str, Any]],
) -> None:
    makefile = root / "Makefile"
    if not makefile.is_file():
        return

    try:
        lines = makefile.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return

    _add_tag(tags, "makefile")
    cwd = str(root)
    seen_targets: set[str] = set()

    for line in lines:
        match = _MAKE_TARGET_RE.match(line)
        if not match:
            continue
        target = match.group(1)
        if (
            target == ".PHONY"
            or target.startswith(".")
            or target.startswith("_")
            or target in seen_targets
        ):
            continue

        has_doc_comment = "##" in line
        if not (has_doc_comment or target in _COMMON_MAKE_TARGETS):
            continue

        seen_targets.add(target)
        lower = target.lower()
        if lower == "test":
            category = "tests"
        elif lower == "seed":
            category = "seeder"
        elif lower in {"up", "down"}:
            category = "container"
        else:
            category = "custom"

        actions.append(
            _make_action(
                name=f"Make: {target}",
                category=category,
                start_cmd=f"make {target}",
                cwd=cwd,
                source="Makefile",
                is_one_shot=target not in _LONG_RUNNING_MAKE_TARGETS,
            )
        )


def _iter_seed_files(root: Path) -> list[Path]:
    found: list[Path] = []
    search_dirs: list[Path] = [root]

    for subdir_name in ("scripts", "seeds"):
        subdir = root / subdir_name
        if subdir.is_dir():
            search_dirs.append(subdir)
            try:
                for child in sorted(subdir.iterdir()):
                    if child.is_dir() and child.name not in _IGNORED_DIRS:
                        search_dirs.append(child)
            except OSError:
                continue

    for directory in search_dirs:
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            if (
                entry.is_file()
                and "seed" in entry.name.lower()
                and entry.suffix.lower() in _SEED_EXTENSIONS
            ):
                found.append(entry)

    return sorted(set(found))


def _detect_seed_scripts(
    root: Path,
    py: str,
    actions: list[dict[str, Any]],
) -> None:
    cwd = str(root)
    for script_path in _iter_seed_files(root):
        rel = _quote_if_spaces(str(script_path.relative_to(root)))
        suffix = script_path.suffix.lower()
        if suffix == ".py":
            cmd = f"{py} {rel}"
        elif suffix == ".js":
            cmd = f"node {rel}"
        elif suffix == ".ts":
            cmd = f"npx tsx {rel}"
        else:
            cmd = f"sh {rel}"

        actions.append(
            _make_action(
                name=f"Seed: {script_path.stem}",
                category="seeder",
                start_cmd=cmd,
                cwd=cwd,
                source="seed-script",
                is_one_shot=True,
            )
        )


def _deduplicate_actions(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str]] = set()
    unique: list[dict[str, Any]] = []
    for action in actions:
        key = (action["start_cmd"], action["cwd"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(action)
    return unique


def scan_repository(repo_path: Path | str) -> dict[str, Any]:
    """Inspect a local directory and return deterministic suggested Quick Actions."""
    root = Path(repo_path).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"Repository path does not exist: {root}")
    if not root.is_dir():
        raise NotADirectoryError(f"Repository path is not a directory: {root}")

    tags: list[str] = []
    actions: list[dict[str, Any]] = []
    py = _detect_python_executable(root)

    _detect_docker_compose(root, tags, actions)
    _detect_node(root, tags, actions)
    _detect_python(root, py, tags, actions)
    _detect_makefile(root, tags, actions)
    _detect_seed_scripts(root, py, actions)

    return {
        "repo_path": str(root),
        "suggested_section_name": root.name,
        "detected_stack": tags,
        "actions": _deduplicate_actions(actions),
    }
