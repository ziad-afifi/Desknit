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
_NESTED_IGNORED_DIRS = _IGNORED_DIRS | {
    "build",
    "dist",
    "out",
    "tests",
    "test",
    "scripts",
    "seeds",
    "packaging",
}
_STATIC_SITE_DIRS = ("website", "site", "public", "www", "landing", "docs")
_STATIC_HOST_MARKERS = ("vercel.json", "netlify.toml", "CNAME", "404.html")
_STATIC_EXCLUDED_SUBDIRS = _NESTED_IGNORED_DIRS | {"frontend", "templates"}
_STATIC_BASE_PORT = 8080
_VENV_SCRIPT_CANDIDATES = (
    (".venv", "bin", ""),
    (".venv", "Scripts", ".exe"),
    ("venv", "bin", ""),
    ("venv", "Scripts", ".exe"),
)
_SCRIPT_TARGET_MODULE_RE = re.compile(r"^([a-zA-Z_][a-zA-Z0-9_.]*):")
_ONE_SHOT_SCRIPT_TOKENS = (
    "check",
    "lint",
    "fmt",
    "format",
    "seed",
    "migrate",
    "test",
    "build",
)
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


def _find_venv_python_rel(root: Path) -> Path | None:
    for parts in _VENV_PYTHON_CANDIDATES:
        candidate = root.joinpath(*parts)
        if candidate.is_file():
            return candidate.relative_to(root)
    return None


def _detect_python_executable(
    root: Path,
    fallback_venv_root: Path | None = None,
) -> str:
    rel = _find_venv_python_rel(root)
    if rel is not None:
        return _quote_if_spaces(str(rel))
    if fallback_venv_root is not None:
        fallback_rel = _find_venv_python_rel(fallback_venv_root)
        if fallback_rel is not None:
            return _quote_if_spaces(str(Path("..") / fallback_rel))
    return "python"


def _find_venv_script_rel(root: Path, script_name: str) -> Path | None:
    for venv_dir, bin_dir, suffix in _VENV_SCRIPT_CANDIDATES:
        candidate = root / venv_dir / bin_dir / f"{script_name}{suffix}"
        if candidate.is_file():
            return candidate.relative_to(root)
    return None


def _resolve_python_script_cmd(
    script_name: str,
    target: str,
    target_dir: Path,
    py: str,
    fallback_venv_root: Path | None = None,
) -> str:
    # Prefer an installed console script in the project's own venv, then parent venv.
    rel = _find_venv_script_rel(target_dir, script_name)
    if rel is not None:
        return _quote_if_spaces(str(rel))
    if fallback_venv_root is not None:
        fallback_rel = _find_venv_script_rel(fallback_venv_root, script_name)
        if fallback_rel is not None:
            return _quote_if_spaces(str(Path("..") / fallback_rel))

    # Fall back to `python -m <module>` when the entry point matches module.path:attr.
    match = _SCRIPT_TARGET_MODULE_RE.match(target.strip())
    if match:
        return f"{py} -m {match.group(1)}"
    return shlex.quote(script_name)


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
    *,
    name_prefix: str | None = None,
    source_prefix: str | None = None,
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

    source = f"{source_prefix}/{compose_path.name}" if source_prefix else compose_path.name
    cwd = str(root)
    up_name = f"{name_prefix}: Docker Compose Up" if name_prefix else "Docker Compose Up"
    _add_tag(tags, "docker-compose")
    actions.append(
        _make_action(
            name=up_name,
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
        svc_label = (
            f"{name_prefix}: Docker: {service}"
            if name_prefix
            else f"Docker: {service}"
        )
        actions.append(
            _make_action(
                name=svc_label,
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
    *,
    name_prefix: str | None = None,
    source_prefix: str | None = None,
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
    source = f"{source_prefix}/package.json" if source_prefix else "package.json"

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

        action_name = (
            f"{name_prefix}: {script_name}"
            if name_prefix
            else f"Node: {script_name}"
        )
        actions.append(
            _make_action(
                name=action_name,
                category=category,
                start_cmd=f"{pm} run {shlex.quote(script_name)}",
                cwd=cwd,
                source=source,
                is_one_shot=is_one_shot,
            )
        )


def _parse_pyproject(
    pyproject_path: Path,
) -> tuple[set[str], dict[str, str], bool] | None:
    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None

    deps: set[str] = set()
    scripts: dict[str, str] = {}
    has_tool_ruff = False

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

        proj_scripts = project.get("scripts")
        if isinstance(proj_scripts, dict):
            for script_name, target in proj_scripts.items():
                if isinstance(script_name, str) and isinstance(target, str):
                    scripts[script_name] = target

    tool = data.get("tool")
    if isinstance(tool, dict):
        poetry = tool.get("poetry")
        if isinstance(poetry, dict):
            poetry_deps = poetry.get("dependencies")
            if isinstance(poetry_deps, dict):
                for key in poetry_deps:
                    if name := _normalize_dep_name(str(key)):
                        deps.add(name)
        has_tool_ruff = isinstance(tool.get("ruff"), dict)

    return deps, scripts, has_tool_ruff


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
    *,
    name_prefix: str | None = None,
    source_prefix: str | None = None,
    fallback_venv_root: Path | None = None,
) -> bool:
    pyproject_path = root / "pyproject.toml"
    requirements_path = root / "requirements.txt"
    manage_py = root / "manage.py"

    has_pyproject = pyproject_path.is_file()
    has_requirements = requirements_path.is_file()
    has_manage_py = manage_py.is_file()

    if not (has_pyproject or has_requirements or has_manage_py):
        return False

    deps: set[str] = set()
    scripts: dict[str, str] = {}
    has_tool_ruff = False
    has_valid_pyproject = False
    has_valid_requirements = False

    if has_pyproject:
        parsed = _parse_pyproject(pyproject_path)
        if parsed is not None:
            pyproject_deps, scripts, has_tool_ruff = parsed
            deps |= pyproject_deps
            has_valid_pyproject = True
    if has_requirements:
        requirements_deps = _collect_requirements_deps(requirements_path)
        if requirements_deps is not None:
            deps |= requirements_deps
            has_valid_requirements = True

    if not (has_valid_pyproject or has_valid_requirements or has_manage_py):
        return False

    source_file = (
        "pyproject.toml"
        if has_valid_pyproject
        else "requirements.txt"
        if has_valid_requirements
        else "manage.py"
    )
    source = f"{source_prefix}/{source_file}" if source_prefix else source_file
    cwd = str(root)
    _add_tag(tags, "python")

    has_web_framework = False

    if "fastapi" in deps or "uvicorn" in deps:
        has_web_framework = True
        app_target = _locate_asgi_app(root)
        actions.append(
            _make_action(
                name=f"{name_prefix}: FastAPI" if name_prefix else "Backend: FastAPI",
                category="backend",
                start_cmd=f"{py} -m uvicorn {app_target} --reload",
                cwd=cwd,
                source=source,
                is_one_shot=False,
            )
        )

    if "django" in deps or has_manage_py:
        has_web_framework = True
        actions.append(
            _make_action(
                name=f"{name_prefix}: Django" if name_prefix else "Backend: Django",
                category="backend",
                start_cmd=f"{py} manage.py runserver",
                cwd=cwd,
                source=source,
                is_one_shot=False,
            )
        )

    if "flask" in deps:
        has_web_framework = True
        actions.append(
            _make_action(
                name=f"{name_prefix}: Flask" if name_prefix else "Backend: Flask",
                category="backend",
                start_cmd=f"{py} -m flask run --reload",
                cwd=cwd,
                source=source,
                is_one_shot=False,
            )
        )

    for script_name, target in scripts.items():
        cmd = _resolve_python_script_cmd(
            script_name,
            target,
            root,
            py,
            fallback_venv_root=fallback_venv_root,
        )
        is_one_shot = any(
            token in script_name.lower() for token in _ONE_SHOT_SCRIPT_TOKENS
        )
        actions.append(
            _make_action(
                name=(
                    f"{name_prefix}: CLI: {script_name}"
                    if name_prefix
                    else f"CLI: {script_name}"
                ),
                category="custom",
                start_cmd=cmd,
                cwd=cwd,
                source=source,
                is_one_shot=is_one_shot,
            )
        )

    if "pytest" in deps or (root / "tests").is_dir():
        actions.append(
            _make_action(
                name=f"{name_prefix}: pytest" if name_prefix else "Tests: pytest",
                category="tests",
                start_cmd=f"{py} -m pytest",
                cwd=cwd,
                source=source,
                is_one_shot=True,
            )
        )

    if "ruff" in deps or has_tool_ruff:
        actions.append(
            _make_action(
                name=f"{name_prefix}: Lint: ruff" if name_prefix else "Lint: ruff",
                category="custom",
                start_cmd=f"{py} -m ruff check .",
                cwd=cwd,
                source=source,
                is_one_shot=True,
            )
        )

    return has_web_framework


def _detect_static_sites(
    root: Path,
    py: str,
    tags: list[str],
    actions: list[dict[str, Any]],
    *,
    has_root_python_web: bool,
) -> None:
    # Increment ports across detected static previews so "Run All" avoids collisions.
    next_port = _STATIC_BASE_PORT
    found = False
    cwd = str(root)

    try:
        children = sorted(root.iterdir())
    except OSError:
        children = []

    for subdir in children:
        if (
            not subdir.is_dir()
            or subdir.name.startswith(".")
            or subdir.name in _STATIC_EXCLUDED_SUBDIRS
        ):
            continue
        # Skip Node-bundled directories; their package.json scripts own the dev/preview server.
        if (subdir / "package.json").is_file():
            continue
        if not (subdir / "index.html").is_file():
            continue

        is_known_dir = subdir.name.lower() in _STATIC_SITE_DIRS
        # Other dirs (like marketing/) qualify only with static-host markers so app templates
        # or frontend/ assets without hosting config are not misidentified as standalone sites.
        has_host_marker = any(
            (subdir / marker).is_file() for marker in _STATIC_HOST_MARKERS
        )
        if not (is_known_dir or has_host_marker):
            continue

        found = True
        actions.append(
            _make_action(
                name=f"Preview: {subdir.name}",
                category="preview",
                start_cmd=(
                    f"{py} -m http.server {next_port}"
                    f" --directory {_quote_if_spaces(subdir.name)}"
                ),
                cwd=cwd,
                source=f"{subdir.name}/index.html",
                is_one_shot=False,
            )
        )
        next_port += 1

    # Only treat root index.html as a standalone static site when no Node or Python
    # web app owns the repository root.
    if (
        (root / "index.html").is_file()
        and not (root / "package.json").is_file()
        and not has_root_python_web
    ):
        found = True
        actions.append(
            _make_action(
                name="Preview: Static Site",
                category="preview",
                start_cmd=f"{py} -m http.server {next_port}",
                cwd=cwd,
                source="index.html",
                is_one_shot=False,
            )
        )

    if found:
        _add_tag(tags, "static-web")


def _detect_nested_subprojects(
    root: Path,
    tags: list[str],
    actions: list[dict[str, Any]],
) -> None:
    try:
        children = sorted(root.iterdir())
    except OSError:
        return

    for sub in children:
        if (
            not sub.is_dir()
            or sub.name.startswith(".")
            or sub.name in _NESTED_IGNORED_DIRS
        ):
            continue

        _detect_docker_compose(
            sub,
            tags,
            actions,
            name_prefix=sub.name,
            source_prefix=sub.name,
        )

        if (sub / "package.json").is_file():
            _detect_node(
                sub,
                tags,
                actions,
                name_prefix=sub.name,
                source_prefix=sub.name,
            )

        if (
            (sub / "pyproject.toml").is_file()
            or (sub / "requirements.txt").is_file()
            or (sub / "manage.py").is_file()
        ):
            sub_py = _detect_python_executable(sub, fallback_venv_root=root)
            _detect_python(
                sub,
                sub_py,
                tags,
                actions,
                name_prefix=sub.name,
                source_prefix=sub.name,
                fallback_venv_root=root,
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
    has_root_python_web = _detect_python(root, py, tags, actions)
    _detect_static_sites(
        root,
        py,
        tags,
        actions,
        has_root_python_web=has_root_python_web,
    )
    _detect_nested_subprojects(root, tags, actions)
    _detect_makefile(root, tags, actions)
    _detect_seed_scripts(root, py, actions)

    return {
        "repo_path": str(root),
        "suggested_section_name": root.name,
        "detected_stack": tags,
        "actions": _deduplicate_actions(actions),
    }


_IMPORTED_DESC_PREFIX = "Imported from "
_CONFLICT_RELATION_RANK = {
    "exact_path": 0,
    "parent_path": 1,
    "child_path": 2,
    "same_name": 3,
}


def extract_section_source_path(section: dict[str, Any]) -> str | None:
    """Return a section's linked repo path, falling back to legacy description prefix."""
    raw_source = section.get("source_path")
    if isinstance(raw_source, str) and raw_source.strip():
        return raw_source.strip()
    desc = section.get("description")
    if isinstance(desc, str) and desc.startswith(_IMPORTED_DESC_PREFIX):
        parsed = desc[len(_IMPORTED_DESC_PREFIX) :].strip()
        return parsed or None
    return None


def normalize_path_key(raw_path: str | Path | None) -> str:
    """Normalize a path string so trailing slashes and `~` compare consistently."""
    if raw_path is None:
        return ""
    text = str(raw_path).strip()
    if not text:
        return ""
    try:
        return str(Path(text).expanduser().resolve())
    except (OSError, RuntimeError):
        return text


def action_dedup_key(action: dict[str, Any]) -> tuple[str, str]:
    """Build the canonical deduplication key `(start_cmd, normalized_cwd)` for an action."""
    return (
        str(action.get("start_cmd") or "").strip(),
        normalize_path_key(action.get("cwd")),
    )


def diff_scanned_actions(
    scanned_actions: list[dict[str, Any]],
    existing_actions: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split scanned actions into `(new_actions, existing_matches)` without mutating inputs."""
    existing_keys = {action_dedup_key(action) for action in existing_actions}
    new_actions: list[dict[str, Any]] = []
    existing_matches: list[dict[str, Any]] = []
    for action in scanned_actions:
        if action_dedup_key(action) in existing_keys:
            existing_matches.append(action)
        else:
            new_actions.append(action)
    return new_actions, existing_matches


def find_section_conflicts(
    repo_path: str | Path,
    suggested_name: str,
    existing_sections: list[dict[str, Any]],
    scanned_actions: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[int, set[tuple[str, str]]]]:
    """Detect path/name conflicts against existing sections and compute per-section diffs."""
    target_path = Path(repo_path).expanduser().resolve()
    target_name_lower = suggested_name.strip().lower()
    ranked_conflicts: list[tuple[int, int, dict[str, Any]]] = []
    existing_keys_map: dict[int, set[tuple[str, str]]] = {}

    for section in existing_sections:
        sec_id = int(section["id"])
        sec_name = str(section.get("name") or "")
        sec_source = extract_section_source_path(section)
        relation: str | None = None

        if sec_source:
            try:
                sec_path = Path(sec_source).expanduser().resolve()
            except (OSError, RuntimeError):
                sec_path = None
            if sec_path is not None:
                if target_path == sec_path:
                    relation = "exact_path"
                elif target_path.is_relative_to(sec_path):
                    relation = "parent_path"
                elif sec_path.is_relative_to(target_path):
                    relation = "child_path"

        if relation is None and sec_name.strip().lower() == target_name_lower:
            relation = "same_name"

        if relation is None:
            continue

        sec_actions = list(section.get("actions") or [])
        new_actions, existing_matches = diff_scanned_actions(scanned_actions, sec_actions)
        existing_keys_map[sec_id] = {action_dedup_key(a) for a in sec_actions}

        conflict = {
            "section_id": sec_id,
            "section_name": sec_name,
            "source_path": sec_source,
            "relation": relation,
            "diff_count": len(new_actions),
            "existing_count": len(existing_matches),
            "total_section_actions": len(sec_actions),
        }
        ranked_conflicts.append((_CONFLICT_RELATION_RANK[relation], sec_id, conflict))

    ranked_conflicts.sort(key=lambda item: (item[0], item[1]))
    conflicts = [item[2] for item in ranked_conflicts]
    return conflicts, existing_keys_map
