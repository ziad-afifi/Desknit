"""Unit and integration tests for backend.repo_scanner."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.config import VALID_ACTION_CATEGORIES
from backend.db import Database
from backend.repo_scanner import scan_repository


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
