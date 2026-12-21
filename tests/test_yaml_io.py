"""Unit and API tests for portable, secret-free actions.yaml import/export."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from backend.db import Database
from backend.main import create_app
from backend.yaml_io import (
    export_board_to_yaml,
    import_board_from_yaml,
    parse_and_validate_yaml,
)


def _make_db(tmp_path: Path, name: str = "test.db") -> Database:
    db = Database(tmp_path / name)
    db.init_db()
    return db


def test_round_trip_export_and_replace_import_resolves_new_chain_ids(
    tmp_path: Path,
) -> None:
    src_db = _make_db(tmp_path, "src.db")
    sec = src_db.create_section("Workspace", description="Main services")
    ticker = src_db.create_action(
        section_id=sec["id"],
        name="Backend API",
        category="backend",
        start_cmd="python -m http.server 8000",
        stop_cmd="pkill -f http.server",
        cwd="/srv/app",
        env_vars={"APP_ENV": "dev"},
        status_cmd="echo ok",
        is_one_shot=False,
    )
    inline_chain = src_db.create_action(
        section_id=sec["id"],
        name="Inline Setup",
        category="seeder",
        start_cmd="",
        cwd="/srv/app",
        is_one_shot=True,
        steps=[
            {
                "type": "command",
                "label": "Migrate",
                "command": "alembic upgrade head",
                "cwd": "/srv/app",
                "env_vars": {"DEBUG": "1"},
            }
        ],
    )
    ref_chain = src_db.create_action(
        section_id=sec["id"],
        name="Reset & Start",
        category="custom",
        start_cmd="",
        cwd="/srv/app",
        is_one_shot=True,
        steps=[
            {
                "type": "command",
                "label": "Clean",
                "command": "rm -rf tmp",
                "cwd": "/srv/app",
            },
            {"type": "action", "action_id": ticker["id"]},
            {"type": "action", "action_id": inline_chain["id"]},
        ],
    )
    assert ref_chain["steps"][1]["action_id"] == ticker["id"]

    yaml_text = export_board_to_yaml(src_db)
    parsed = yaml.safe_load(yaml_text)
    assert parsed["version"] == 1
    assert [s["name"] for s in parsed["sections"]] == ["Demo Sandbox", "Workspace"]

    # Exported chain references must use portable section_name/action_name, not numeric IDs.
    exported_workspace = next(s for s in parsed["sections"] if s["name"] == "Workspace")
    exported_ref_chain = next(
        a for a in exported_workspace["actions"] if a["name"] == "Reset & Start"
    )
    assert exported_ref_chain["steps"][1] == {
        "type": "action",
        "section_name": "Workspace",
        "action_name": "Backend API",
    }

    # Import into a fresh DB where numeric IDs differ from src_db.
    dst_db = _make_db(tmp_path, "dst.db")
    dst_db.create_section("Old Dummy", description="Will be replaced")
    # Seed extra actions so new IDs are offset relative to src_db.
    other = dst_db.create_section("Extra")
    for i in range(5):
        dst_db.create_action(
            section_id=other["id"],
            name=f"Filler {i}",
            start_cmd="echo filler",
            cwd="/tmp",
        )

    result = import_board_from_yaml(dst_db, yaml_text, mode="replace")
    assert result["mode"] == "replace"
    assert result["sections_imported"] == 2
    assert result["actions_imported"] == 5
    assert result["chains_imported"] == 2

    sections = dst_db.list_sections_with_actions()
    assert [s["name"] for s in sections] == ["Demo Sandbox", "Workspace"]
    actions_by_name = {a["name"]: a for a in sections[1]["actions"]}

    new_ticker = actions_by_name["Backend API"]
    new_inline = actions_by_name["Inline Setup"]
    new_ref = actions_by_name["Reset & Start"]

    assert new_ticker["id"] != ticker["id"]
    assert new_ticker["env_vars"] == {"APP_ENV": "dev"}
    assert new_inline["steps"][0]["command"] == "alembic upgrade head"
    assert new_inline["steps"][0]["env_vars"] == {"DEBUG": "1"}
    assert new_ref["steps"][1] == {"type": "action", "action_id": new_ticker["id"]}
    assert new_ref["steps"][2] == {"type": "action", "action_id": new_inline["id"]}


def test_import_supports_forward_action_references(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    yaml_text = """
version: 1
sections:
  - name: "Ops"
    actions:
      - name: "Deploy All"
        cwd: "/srv"
        is_one_shot: true
        steps:
          - type: "action"
            section_name: "Ops"
            action_name: "Build App"
      - name: "Build App"
        category: "tests"
        start_cmd: "echo build"
        cwd: "/srv"
"""
    result = import_board_from_yaml(db, yaml_text, mode="replace")
    assert result["actions_imported"] == 2
    assert result["chains_imported"] == 1
    actions = {a["name"]: a for a in result["sections"][0]["actions"]}
    assert actions["Deploy All"]["steps"] == [
        {"type": "action", "action_id": actions["Build App"]["id"]}
    ]


def test_merge_mode_preserves_existing_sections_and_appends_imported(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    existing = db.create_section("Existing")
    existing_act = db.create_action(
        section_id=existing["id"],
        name="Original Action",
        start_cmd="echo orig",
        cwd="/tmp",
    )
    yaml_text = """
version: 1
sections:
  - name: "Imported"
    description: "Added via merge"
    actions:
      - name: "Follow-up Chain"
        cwd: "/tmp"
        steps:
          - type: "action"
            section_name: "Existing"
            action_name: "Original Action"
"""
    result = import_board_from_yaml(db, yaml_text, mode="merge")
    assert result["mode"] == "merge"
    assert [s["name"] for s in result["sections"]] == ["Demo Sandbox", "Existing", "Imported"]
    chain = result["sections"][2]["actions"][0]
    assert chain["steps"] == [{"type": "action", "action_id": existing_act["id"]}]


@pytest.mark.parametrize(
    ("yaml_text", "match"),
    [
        ("sections: [unclosed", "Invalid YAML"),
        ("version: 2\nsections: []", "Unsupported actions.yaml version"),
        (
            "version: 1\nsections:\n  - name: S\n    actions:\n      - name: A\n"
            "        category: bogus\n        start_cmd: echo 1\n        cwd: /tmp\n",
            "category",
        ),
        (
            "version: 1\nsections:\n  - name: S\n    actions:\n      - name: A\n"
            "        cwd: /tmp\n",
            "start_cmd",
        ),
    ],
)
def test_parse_and_validate_rejects_invalid_yaml(yaml_text: str, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        parse_and_validate_yaml(yaml_text)


def test_failed_replace_import_does_not_wipe_existing_db(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    sec = db.create_section("Keep Me")
    db.create_action(section_id=sec["id"], name="Alive", start_cmd="echo ok", cwd="/tmp")

    yaml_text = """
version: 1
sections:
  - name: "Broken"
    actions:
      - name: "Bad Chain"
        cwd: "/tmp"
        steps:
          - type: "action"
            section_name: "Nowhere"
            action_name: "Missing"
"""
    with pytest.raises(ValueError, match="missing action"):
        import_board_from_yaml(db, yaml_text, mode="replace")

    sections = db.list_sections_with_actions()
    assert [s["name"] for s in sections] == ["Demo Sandbox", "Keep Me"]


@pytest.mark.parametrize(
    "secret_key",
    [
        "api_key",
        "MY_APIKEY",
        "client_secret",
        "AUTH_TOKEN",
        "db_password",
        "passphrase",
        "private_key",
    ],
)
def test_rejects_secret_keys_on_import(secret_key: str) -> None:
    top_level = f"version: 1\n{secret_key}: hunter2\nsections: []\n"
    with pytest.raises(ValueError, match="Secrets must not be stored in actions.yaml"):
        parse_and_validate_yaml(top_level)

    action_env = f"""
version: 1
sections:
  - name: "S"
    actions:
      - name: "A"
        start_cmd: "echo hi"
        cwd: "/tmp"
        env_vars:
          {secret_key}: "hunter2"
"""
    with pytest.raises(ValueError, match="Secrets must not be stored in actions.yaml"):
        parse_and_validate_yaml(action_env)

    step_env = f"""
version: 1
sections:
  - name: "S"
    actions:
      - name: "Chain"
        cwd: "/tmp"
        steps:
          - type: "command"
            command: "echo hi"
            env_vars:
              {secret_key}: "hunter2"
"""
    with pytest.raises(ValueError, match="Secrets must not be stored in actions.yaml"):
        parse_and_validate_yaml(step_env)


def test_export_omits_secret_like_env_vars(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    sec = db.create_section("Legacy")
    db.create_action(
        section_id=sec["id"],
        name="Legacy Service",
        start_cmd="echo run",
        cwd="/tmp",
        env_vars={"APP_MODE": "prod", "OPENAI_API_KEY": "sk-test", "DB_PASSWORD": "pw"},
    )
    db.create_action(
        section_id=sec["id"],
        name="Legacy Chain",
        start_cmd="",
        cwd="/tmp",
        steps=[
            {
                "type": "command",
                "label": "Run",
                "command": "echo hi",
                "env_vars": {"SAFE_FLAG": "1", "AUTH_TOKEN": "tok-123"},
            }
        ],
    )

    yaml_text = export_board_to_yaml(db)
    assert "sk-test" not in yaml_text
    assert "OPENAI_API_KEY" not in yaml_text
    assert "DB_PASSWORD" not in yaml_text
    assert "tok-123" not in yaml_text
    assert "AUTH_TOKEN" not in yaml_text
    assert "APP_MODE" in yaml_text
    assert "SAFE_FLAG" in yaml_text


def test_yaml_api_routes(tmp_path: Path) -> None:
    with TestClient(create_app(db_path=tmp_path / "api.db")) as client:
        # Export raw YAML download
        raw_resp = client.get("/api/actions/export.yaml")
        assert raw_resp.status_code == 200
        assert "application/x-yaml" in raw_resp.headers["content-type"]
        assert 'filename="actions.yaml"' in raw_resp.headers["content-disposition"]
        yaml_text = raw_resp.text
        assert "Demo Sandbox" in yaml_text

        # Export JSON envelope for UI preview
        json_resp = client.get("/api/actions/export.yaml?format=json")
        assert json_resp.status_code == 200
        assert json_resp.json()["filename"] == "actions.yaml"
        assert "Demo Sandbox" in json_resp.json()["yaml"]

        # Preview valid YAML
        preview_resp = client.post(
            "/api/actions/import-yaml/preview",
            json={"yaml_text": yaml_text},
        )
        assert preview_resp.status_code == 200
        preview_data = preview_resp.json()
        assert preview_data["section_count"] == 1
        assert preview_data["action_count"] == 2
        assert preview_data["warnings"] == []

        # Preview warns on unresolved action reference
        warn_yaml = """
version: 1
sections:
  - name: "W"
    actions:
      - name: "C"
        cwd: "/tmp"
        steps:
          - type: "action"
            section_name: "Ghost"
            action_name: "Missing"
"""
        warn_resp = client.post(
            "/api/actions/import-yaml/preview",
            json={"yaml_text": warn_yaml},
        )
        assert warn_resp.status_code == 200
        assert len(warn_resp.json()["warnings"]) == 1

        # Preview rejects secret-like env var
        bad_preview = client.post(
            "/api/actions/import-yaml/preview",
            json={"yaml_text": "version: 1\napi_key: nope\nsections: []\n"},
        )
        assert bad_preview.status_code == 400

        # Merge import appends a new section while preserving seeded Demo Sandbox
        merge_yaml = """
version: 1
sections:
  - name: "Imported Merge"
    description: "Merged"
    actions:
      - name: "Ping"
        start_cmd: "echo ping"
        cwd: "/tmp"
"""
        merge_resp = client.post(
            "/api/actions/import-yaml",
            json={"yaml_text": merge_yaml, "mode": "merge"},
        )
        assert merge_resp.status_code == 200
        merge_data = merge_resp.json()
        assert merge_data["mode"] == "merge"
        assert [s["name"] for s in merge_data["sections"]] == [
            "Demo Sandbox",
            "Imported Merge",
        ]

        # Failed replace returns 400 and preserves existing sections
        bad_replace = client.post(
            "/api/actions/import-yaml",
            json={"yaml_text": warn_yaml, "mode": "replace"},
        )
        assert bad_replace.status_code == 400
        after_fail = client.get("/api/sections").json()
        assert [s["name"] for s in after_fail] == ["Demo Sandbox", "Imported Merge"]

        # Valid replace wipes previous sections and imports only the new board
        replace_resp = client.post(
            "/api/actions/import-yaml",
            json={"yaml_text": merge_yaml, "mode": "replace"},
        )
        assert replace_resp.status_code == 200
        replace_data = replace_resp.json()
        assert replace_data["mode"] == "replace"
        assert [s["name"] for s in replace_data["sections"]] == ["Imported Merge"]
