"""Unit and integration tests for backend.repo_scanner."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.config import VALID_ACTION_CATEGORIES
from backend.db import Database
from backend.repo_scanner import (
    diff_scanned_actions,
    extract_section_source_path,
    find_section_conflicts,
    normalize_path_key,
    scan_repository,
)


def _by_cmd(result: dict) -> dict[str, dict]:
    return {action["start_cmd"]: action for action in result["actions"]}


def _assert_action_schema(result: dict, expected_cwd: Path) -> None:
    expected_keys = {
        "name",
        "category",
        "start_cmd",
        "stop_cmd",
        "cwd",
        "env_vars",
        "status_cmd",
        "is_one_shot",
        "source",
        "selected",
    }
    for action in result["actions"]:
        assert expected_keys.issubset(action.keys())
        assert action["category"] in VALID_ACTION_CATEGORIES
        assert action["cwd"] == str(expected_cwd.resolve())
        assert action["env_vars"] == {}
        assert action["status_cmd"] is None
        assert isinstance(action["is_one_shot"], bool)
        assert action["selected"] is True


@pytest.mark.parametrize(
    ("lockfile", "expected_pm"),
    [
        ("pnpm-lock.yaml", "pnpm"),
        ("yarn.lock", "yarn"),
        ("bun.lockb", "bun"),
        ("bun.lock", "bun"),
        (None, "npm"),
    ],
)
def test_node_package_manager_and_scripts(
    tmp_path: Path, lockfile: str | None, expected_pm: str
) -> None:
    pkg = {
        "name": "web-app",
        "dependencies": {"react": "^18.0.0"},
        "scripts": {
            "dev": "vite",
            "build": "vite build",
            "test": "vitest run",
            "preview": "vite preview",
            "lint": "eslint .",
            "seed:db": "node scripts/seed.js",
            "unrelated": "echo hi",
        },
    }
    (tmp_path / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    if lockfile is not None:
        (tmp_path / lockfile).write_text("", encoding="utf-8")

    result = scan_repository(tmp_path)
    _assert_action_schema(result, tmp_path)

    assert result["suggested_section_name"] == tmp_path.name
    assert result["detected_stack"] == [f"node:{expected_pm}"]

    cmds = _by_cmd(result)
    assert f"{expected_pm} run dev" in cmds
    assert cmds[f"{expected_pm} run dev"]["category"] == "frontend"
    assert cmds[f"{expected_pm} run dev"]["is_one_shot"] is False

    assert cmds[f"{expected_pm} run preview"]["category"] == "preview"
    assert cmds[f"{expected_pm} run preview"]["is_one_shot"] is False

    assert cmds[f"{expected_pm} run build"]["category"] == "custom"
    assert cmds[f"{expected_pm} run build"]["is_one_shot"] is True

    assert cmds[f"{expected_pm} run test"]["category"] == "tests"
    assert cmds[f"{expected_pm} run test"]["is_one_shot"] is True

    assert cmds[f"{expected_pm} run lint"]["category"] == "custom"
    assert cmds[f"{expected_pm} run lint"]["is_one_shot"] is True

    assert cmds[f"{expected_pm} run seed:db"]["category"] == "seeder"
    assert cmds[f"{expected_pm} run seed:db"]["is_one_shot"] is True
    assert f"{expected_pm} run unrelated" not in cmds


def test_node_backend_category_inference(tmp_path: Path) -> None:
    pkg = {
        "name": "api",
        "dependencies": {"express": "^4.19.0"},
        "scripts": {"start": "node server.js"},
    }
    (tmp_path / "package.json").write_text(json.dumps(pkg), encoding="utf-8")

    result = scan_repository(tmp_path)
    cmds = _by_cmd(result)
    assert cmds["npm run start"]["category"] == "backend"
    assert cmds["npm run start"]["is_one_shot"] is False


def test_docker_compose_yml_and_compose_yaml(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()
    (repo_a / "docker-compose.yml").write_text(
        "services:\n  db:\n    image: postgres:16\n  redis:\n    image: redis:7\n",
        encoding="utf-8",
    )

    result_a = scan_repository(repo_a)
    _assert_action_schema(result_a, repo_a)
    assert result_a["detected_stack"] == ["docker-compose"]
    cmds_a = _by_cmd(result_a)
    assert cmds_a["docker compose up"]["stop_cmd"] == "docker compose down"
    assert cmds_a["docker compose up"]["category"] == "container"
    assert cmds_a["docker compose up db"]["stop_cmd"] == "docker compose stop db"
    assert cmds_a["docker compose up redis"]["name"] == "Docker: redis"

    repo_b = tmp_path / "repo_b"
    repo_b.mkdir()
    (repo_b / "compose.yaml").write_text(
        "services:\n  web:\n    image: nginx:alpine\n",
        encoding="utf-8",
    )

    result_b = scan_repository(repo_b)
    cmds_b = _by_cmd(result_b)
    assert "docker compose up" in cmds_b
    assert cmds_b["docker compose up web"]["source"] == "compose.yaml"


def test_python_pyproject_venv_fastapi_pytest(tmp_path: Path) -> None:
    venv_py = tmp_path / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("", encoding="utf-8")

    backend_main = tmp_path / "backend" / "main.py"
    backend_main.parent.mkdir(parents=True)
    backend_main.write_text("app = object()\n", encoding="utf-8")

    (tmp_path / "pyproject.toml").write_text(
        """
[project]
name = "demo-api"
dependencies = ["fastapi>=0.110", "uvicorn[standard]"]

[project.optional-dependencies]
dev = ["pytest>=8.0"]
""",
        encoding="utf-8",
    )

    result = scan_repository(tmp_path)
    _assert_action_schema(result, tmp_path)
    assert result["detected_stack"] == ["python"]

    expected_py = str(Path(".venv") / "bin" / "python")
    cmds = _by_cmd(result)
    assert f"{expected_py} -m uvicorn backend.main:app --reload" in cmds
    assert cmds[f"{expected_py} -m uvicorn backend.main:app --reload"]["category"] == "backend"
    assert cmds[f"{expected_py} -m uvicorn backend.main:app --reload"]["is_one_shot"] is False

    assert f"{expected_py} -m pytest" in cmds
    assert cmds[f"{expected_py} -m pytest"]["category"] == "tests"
    assert cmds[f"{expected_py} -m pytest"]["is_one_shot"] is True


def test_python_requirements_django_and_flask(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text(
        "# web deps\nDjango==5.0\nflask>=3.0\n",
        encoding="utf-8",
    )
    (tmp_path / "manage.py").write_text("", encoding="utf-8")

    result = scan_repository(tmp_path)
    _assert_action_schema(result, tmp_path)
    assert result["detected_stack"] == ["python"]

    cmds = _by_cmd(result)
    assert "python manage.py runserver" in cmds
    assert cmds["python manage.py runserver"]["category"] == "backend"
    assert "python -m flask run --reload" in cmds
    assert cmds["python -m flask run --reload"]["category"] == "backend"


def test_makefile_targets(tmp_path: Path) -> None:
    (tmp_path / "Makefile").write_text(
        """
.PHONY: dev test _internal custom-doc
dev: ## Start dev server
\t@echo dev

test:
\t@echo test

seed:
\t@echo seed

up:
\t@echo up

_internal: ## Should be ignored
\t@echo secret

custom-doc: ## Documented helper
\t@echo custom

undocumented:
\t@echo skip
""",
        encoding="utf-8",
    )

    result = scan_repository(tmp_path)
    _assert_action_schema(result, tmp_path)
    assert result["detected_stack"] == ["makefile"]

    cmds = _by_cmd(result)
    assert "make dev" in cmds
    assert cmds["make dev"]["is_one_shot"] is False
    assert cmds["make test"]["category"] == "tests"
    assert cmds["make test"]["is_one_shot"] is True
    assert cmds["make seed"]["category"] == "seeder"
    assert cmds["make up"]["category"] == "container"
    assert cmds["make up"]["is_one_shot"] is False
    assert "make custom-doc" in cmds
    assert "make _internal" not in cmds
    assert "make undocumented" not in cmds
    assert "make .PHONY" not in cmds


def test_seed_scripts_detection(tmp_path: Path) -> None:
    scripts_dir = tmp_path / "scripts"
    seeds_dir = tmp_path / "seeds"
    nested_dir = seeds_dir / "nested"
    scripts_dir.mkdir()
    nested_dir.mkdir(parents=True)

    (scripts_dir / "seed_users.py").write_text("print('seed')\n", encoding="utf-8")
    (seeds_dir / "demo_seed.js").write_text("console.log('seed')\n", encoding="utf-8")
    (nested_dir / "local_seed.sh").write_text("echo seed\n", encoding="utf-8")
    (tmp_path / "seed_data.ts").write_text("console.log('ts')\n", encoding="utf-8")
    (scripts_dir / "helper.py").write_text("print('nope')\n", encoding="utf-8")

    result = scan_repository(tmp_path)
    _assert_action_schema(result, tmp_path)

    cmds = _by_cmd(result)
    py_cmd = f"python {Path('scripts') / 'seed_users.py'}"
    js_cmd = f"node {Path('seeds') / 'demo_seed.js'}"
    sh_cmd = f"sh {Path('seeds') / 'nested' / 'local_seed.sh'}"
    ts_cmd = "npx tsx seed_data.ts"

    for cmd in (py_cmd, js_cmd, sh_cmd, ts_cmd):
        assert cmd in cmds
        assert cmds[cmd]["category"] == "seeder"
        assert cmds[cmd]["is_one_shot"] is True
        assert cmds[cmd]["source"] == "seed-script"

    assert f"python {Path('scripts') / 'helper.py'}" not in cmds


def test_malformed_configs_and_error_cases(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text("{invalid json", encoding="utf-8")
    (tmp_path / "docker-compose.yml").write_text("services: [unclosed", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[project\nbroken", encoding="utf-8")
    (tmp_path / "Makefile").write_text("test:\n\t@echo ok\n", encoding="utf-8")

    result = scan_repository(tmp_path)
    assert result["detected_stack"] == ["makefile"]
    assert "make test" in _by_cmd(result)

    with pytest.raises(FileNotFoundError):
        scan_repository(tmp_path / "does-not-exist")

    file_path = tmp_path / "Makefile"
    with pytest.raises(NotADirectoryError):
        scan_repository(file_path)


def test_integration_with_database_bulk_create(tmp_path: Path) -> None:
    repo = tmp_path / "my-repo"
    repo.mkdir()
    (repo / "docker-compose.yml").write_text(
        "services:\n  api:\n    image: python:3.11\n", encoding="utf-8"
    )
    (repo / "package.json").write_text(
        json.dumps({"scripts": {"dev": "vite", "test": "vitest"}}),
        encoding="utf-8",
    )
    (repo / "scripts").mkdir()
    (repo / "scripts" / "seed_demo.py").write_text("print('ok')\n", encoding="utf-8")

    scan = scan_repository(repo)
    assert len(scan["actions"]) >= 5

    db = Database(tmp_path / "tether_test.db")
    db.init_db()

    section = db.bulk_create_section_with_actions(
        name=scan["suggested_section_name"],
        actions=scan["actions"],
        description=f"Imported from {scan['repo_path']}",
    )
    assert section["name"] == "my-repo"
    assert len(section["actions"]) == len(scan["actions"])
    persisted_cmds = {a["start_cmd"] for a in section["actions"]}
    expected_cmds = {a["start_cmd"] for a in scan["actions"]}
    assert persisted_cmds == expected_cmds


def test_static_site_detection_and_port_increment(tmp_path: Path) -> None:
    for subdir in ("docs", "website", "frontend", "app", "marketing"):
        (tmp_path / subdir).mkdir()
        (tmp_path / subdir / "index.html").write_text("<html></html>\n", encoding="utf-8")

    # app/ is owned by a Node bundler and must be skipped.
    (tmp_path / "app" / "package.json").write_text(
        json.dumps({"name": "app", "scripts": {"dev": "vite"}}),
        encoding="utf-8",
    )
    # marketing/ is not in _STATIC_SITE_DIRS, so vercel.json qualifies it.
    (tmp_path / "marketing" / "vercel.json").write_text("{}", encoding="utf-8")

    result = scan_repository(tmp_path)
    assert "static-web" in result["detected_stack"]

    by_name = {a["name"]: a for a in result["actions"]}
    # Sorted directory order: docs -> 8080, marketing -> 8081, website -> 8082.
    assert by_name["Preview: docs"]["start_cmd"] == "python -m http.server 8080 --directory docs"
    assert by_name["Preview: docs"]["category"] == "preview"
    assert by_name["Preview: docs"]["cwd"] == str(tmp_path.resolve())
    assert by_name["Preview: docs"]["source"] == "docs/index.html"
    assert by_name["Preview: docs"]["is_one_shot"] is False

    assert (
        by_name["Preview: marketing"]["start_cmd"]
        == "python -m http.server 8081 --directory marketing"
    )
    assert by_name["Preview: marketing"]["source"] == "marketing/index.html"

    assert (
        by_name["Preview: website"]["start_cmd"]
        == "python -m http.server 8082 --directory website"
    )
    assert by_name["Preview: website"]["source"] == "website/index.html"

    assert "Preview: frontend" not in by_name
    assert "Preview: app" not in by_name


def test_root_static_site_only_when_standalone(tmp_path: Path) -> None:
    standalone = tmp_path / "standalone"
    standalone.mkdir()
    (standalone / "index.html").write_text("<html></html>\n", encoding="utf-8")

    standalone_res = scan_repository(standalone)
    _assert_action_schema(standalone_res, standalone)
    assert standalone_res["detected_stack"] == ["static-web"]
    cmds = _by_cmd(standalone_res)
    assert "python -m http.server 8080" in cmds
    assert cmds["python -m http.server 8080"]["name"] == "Preview: Static Site"
    assert cmds["python -m http.server 8080"]["category"] == "preview"
    assert cmds["python -m http.server 8080"]["source"] == "index.html"
    assert cmds["python -m http.server 8080"]["is_one_shot"] is False

    node_root = tmp_path / "node_root"
    node_root.mkdir()
    (node_root / "index.html").write_text("<html></html>\n", encoding="utf-8")
    (node_root / "package.json").write_text(
        json.dumps({"scripts": {"dev": "vite"}}),
        encoding="utf-8",
    )
    node_res = scan_repository(node_root)
    assert "static-web" not in node_res["detected_stack"]
    assert all(a["name"] != "Preview: Static Site" for a in node_res["actions"])

    py_web_root = tmp_path / "py_web_root"
    py_web_root.mkdir()
    (py_web_root / "index.html").write_text("<html></html>\n", encoding="utf-8")
    (py_web_root / "pyproject.toml").write_text(
        '[project]\nname = "api"\ndependencies = ["fastapi"]\n',
        encoding="utf-8",
    )
    py_res = scan_repository(py_web_root)
    assert "static-web" not in py_res["detected_stack"]
    assert all(a["name"] != "Preview: Static Site" for a in py_res["actions"])


def test_python_scripts_and_ruff_detection(tmp_path: Path) -> None:
    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("", encoding="utf-8")
    (venv_bin / "my-app").write_text("", encoding="utf-8")

    (tmp_path / "pyproject.toml").write_text(
        """
[project]
name = "demo"
dependencies = []

[project.scripts]
my-app = "demo.main:main"
demo-seed = "demo.seed:run"
demo-lint = "demo.lint:check"
weird = "not a module"

[tool.ruff]
line-length = 100
""",
        encoding="utf-8",
    )

    result = scan_repository(tmp_path)
    _assert_action_schema(result, tmp_path)
    by_name = {a["name"]: a for a in result["actions"]}

    expected_py = str(Path(".venv") / "bin" / "python")
    expected_bin = str(Path(".venv") / "bin" / "my-app")

    assert by_name["CLI: my-app"]["start_cmd"] == expected_bin
    assert by_name["CLI: my-app"]["category"] == "custom"
    assert by_name["CLI: my-app"]["is_one_shot"] is False

    assert by_name["CLI: demo-seed"]["start_cmd"] == f"{expected_py} -m demo.seed"
    assert by_name["CLI: demo-seed"]["is_one_shot"] is True

    assert by_name["CLI: demo-lint"]["start_cmd"] == f"{expected_py} -m demo.lint"
    assert by_name["CLI: demo-lint"]["is_one_shot"] is True

    assert by_name["CLI: weird"]["start_cmd"] == "weird"
    assert by_name["CLI: weird"]["is_one_shot"] is False

    assert by_name["Lint: ruff"]["start_cmd"] == f"{expected_py} -m ruff check ."
    assert by_name["Lint: ruff"]["category"] == "custom"
    assert by_name["Lint: ruff"]["is_one_shot"] is True

    # Also detect ruff via optional dev dependency without [tool.ruff].
    dep_only = tmp_path / "dep_only"
    dep_only.mkdir()
    (dep_only / "pyproject.toml").write_text(
        '[project]\nname = "d"\n[project.optional-dependencies]\ndev = ["ruff"]\n',
        encoding="utf-8",
    )
    dep_res = scan_repository(dep_only)
    dep_by_name = {a["name"]: a for a in dep_res["actions"]}
    assert dep_by_name["Lint: ruff"]["start_cmd"] == "python -m ruff check ."
    assert dep_by_name["Lint: ruff"]["is_one_shot"] is True


def test_nested_subprojects_monorepo(tmp_path: Path) -> None:
    # Root venv inherited by api/
    root_venv_py = tmp_path / ".venv" / "bin" / "python"
    root_venv_py.parent.mkdir(parents=True)
    root_venv_py.write_text("", encoding="utf-8")

    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "pnpm-lock.yaml").write_text("", encoding="utf-8")
    (frontend / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"react": "^18.0.0"},
                "scripts": {"dev": "vite", "build": "vite build"},
            }
        ),
        encoding="utf-8",
    )

    api = tmp_path / "api"
    api.mkdir()
    (api / "main.py").write_text("app = object()\n", encoding="utf-8")
    (api / "pyproject.toml").write_text(
        """
[project]
name = "api"
dependencies = ["fastapi"]

[project.optional-dependencies]
dev = ["pytest", "ruff"]

[project.scripts]
api-cli = "api.cli:main"
""",
        encoding="utf-8",
    )

    infra = tmp_path / "infra"
    infra.mkdir()
    (infra / "compose.yaml").write_text(
        "services:\n  postgres:\n    image: postgres:16\n",
        encoding="utf-8",
    )

    website = tmp_path / "website"
    website.mkdir()
    (website / "index.html").write_text("<html></html>\n", encoding="utf-8")

    result = scan_repository(tmp_path)
    assert "node:pnpm" in result["detected_stack"]
    assert "python" in result["detected_stack"]
    assert "docker-compose" in result["detected_stack"]
    assert "static-web" in result["detected_stack"]

    by_name = {a["name"]: a for a in result["actions"]}
    inherited_py = str(Path("..") / ".venv" / "bin" / "python")

    assert by_name["frontend: dev"]["cwd"] == str(frontend.resolve())
    assert by_name["frontend: dev"]["source"] == "frontend/package.json"
    assert by_name["frontend: dev"]["category"] == "frontend"
    assert by_name["frontend: dev"]["start_cmd"] == "pnpm run dev"

    assert by_name["api: FastAPI"]["cwd"] == str(api.resolve())
    assert by_name["api: FastAPI"]["source"] == "api/pyproject.toml"
    assert by_name["api: FastAPI"]["start_cmd"] == f"{inherited_py} -m uvicorn main:app --reload"
    assert by_name["api: pytest"]["start_cmd"] == f"{inherited_py} -m pytest"
    assert by_name["api: Lint: ruff"]["start_cmd"] == f"{inherited_py} -m ruff check ."
    assert by_name["api: CLI: api-cli"]["start_cmd"] == f"{inherited_py} -m api.cli"

    assert by_name["infra: Docker Compose Up"]["cwd"] == str(infra.resolve())
    assert by_name["infra: Docker Compose Up"]["source"] == "infra/compose.yaml"
    assert by_name["infra: Docker: postgres"]["category"] == "container"

    assert by_name["Preview: website"]["cwd"] == str(tmp_path.resolve())
    assert by_name["Preview: website"]["source"] == "website/index.html"
    assert by_name["Preview: website"]["category"] == "preview"


def test_scan_desknit_repo_layout() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    result = scan_repository(repo_root)

    assert "python" in result["detected_stack"]
    assert "static-web" in result["detected_stack"]

    by_name = {a["name"]: a for a in result["actions"]}
    assert "Backend: FastAPI" in by_name
    assert "CLI: desknit" in by_name
    assert "CLI: desknit-mcp" in by_name
    assert "Tests: pytest" in by_name
    assert "Lint: ruff" in by_name
    assert "Preview: website" in by_name


def test_conflict_detection_relations_and_priority(tmp_path: Path) -> None:
    repo = tmp_path / "monorepo"
    child = repo / "frontend"
    other = tmp_path / "other"
    child.mkdir(parents=True)
    other.mkdir()

    existing_sections = [
        {
            "id": 40,
            "name": "monorepo",
            "description": "manual section with same name",
            "source_path": None,
            "actions": [],
        },
        {
            "id": 30,
            "name": "Frontend Subfolder",
            "description": f"Imported from {child}",
            "source_path": None,
            "actions": [
                {"start_cmd": "npm run dev", "cwd": str(child)},
            ],
        },
        {
            "id": 20,
            "name": "Workspace Root",
            "description": "",
            "source_path": str(tmp_path),
            "actions": [
                {"start_cmd": "npm run test", "cwd": str(repo)},
            ],
        },
        {
            "id": 10,
            "name": "Monorepo Exact",
            "description": "",
            "source_path": f"{repo}/",
            "actions": [
                {"start_cmd": "npm run dev", "cwd": f"{child}/"},
                {"start_cmd": "make lint", "cwd": str(repo)},
            ],
        },
        {
            "id": 50,
            "name": "Unrelated",
            "description": "",
            "source_path": str(other),
            "actions": [],
        },
    ]

    scanned_actions = [
        {"name": "dev", "start_cmd": "npm run dev", "cwd": str(child)},
        {"name": "test", "start_cmd": "npm run test", "cwd": str(repo)},
        {"name": "build", "start_cmd": "npm run build", "cwd": str(child)},
    ]

    conflicts, existing_keys_map = find_section_conflicts(
        repo, "monorepo", existing_sections, scanned_actions
    )
    assert [c["section_id"] for c in conflicts] == [10, 20, 30, 40]
    assert [c["relation"] for c in conflicts] == [
        "exact_path",
        "parent_path",
        "child_path",
        "same_name",
    ]
    assert conflicts[0]["diff_count"] == 2
    assert conflicts[0]["existing_count"] == 1
    assert conflicts[0]["total_section_actions"] == 2
    assert conflicts[1]["diff_count"] == 2
    assert conflicts[1]["existing_count"] == 1
    assert conflicts[2]["diff_count"] == 2
    assert conflicts[2]["existing_count"] == 1
    assert conflicts[3]["diff_count"] == 3
    assert conflicts[3]["existing_count"] == 0
    assert 50 not in existing_keys_map


def test_diff_and_path_normalization_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "demo"
    repo.mkdir()

    assert normalize_path_key("~/demo/") == str(repo.resolve())
    assert extract_section_source_path(
        {"source_path": str(repo), "description": "Imported from /wrong"}
    ) == str(repo)
    assert extract_section_source_path(
        {"source_path": "", "description": f"  Imported from {repo}  ".lstrip()}
    ) == str(repo)
    assert extract_section_source_path({"source_path": None, "description": "Custom"}) is None

    scanned = [
        {"name": "Dev", "start_cmd": "npm run dev", "cwd": "~/demo/"},
        {"name": "Build", "start_cmd": "npm run build", "cwd": str(repo)},
    ]
    existing = [
        {"name": "Custom Dev", "start_cmd": "  npm run dev  ", "cwd": str(repo)},
    ]
    new_actions, matches = diff_scanned_actions(scanned, existing)
    assert [a["name"] for a in new_actions] == ["Build"]
    assert [a["name"] for a in matches] == ["Dev"]
