"""Tests for DB migration v7, section rescan, and smart import conflict resolution."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.db import Database
from backend.main import create_app


def _make_legacy_v6_db(db_path: Path, legacy_repo: str) -> None:
    """Create a schema at version 6 (without sections.source_path) to test migration v7."""
    db = Database(db_path)
    db.init_db()
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version = 7")
        conn.execute("ALTER TABLE sections DROP COLUMN source_path")
        conn.execute(
            """
            INSERT INTO sections (
                name, description, sort_order, is_collapsed, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "Legacy Import",
                f"Imported from {legacy_repo}",
                10,
                0,
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        conn.execute(
            """
            INSERT INTO sections (
                name, description, sort_order, is_collapsed, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "Manual Section",
                "Hand-created section",
                11,
                0,
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        conn.commit()


def test_migration_v7_backfills_legacy_source_path_and_idempotency(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    legacy_repo = str((tmp_path / "demo").resolve())
    _make_legacy_v6_db(db_path, legacy_repo)

    db = Database(db_path)
    db.init_db()
    # Calling init_db again must be completely safe and idempotent.
    db.init_db()

    sections = {s["name"]: s for s in db.list_sections_with_actions()}
    assert sections["Legacy Import"]["source_path"] == legacy_repo
    assert sections["Manual Section"]["source_path"] is None

    # update_section normalizes blank source_path to None.
    updated = db.update_section(sections["Legacy Import"]["id"], source_path="   ")
    assert updated is not None
    assert updated["source_path"] is None

    with sqlite3.connect(db_path) as conn:
        versions = {
            int(row[0])
            for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
    assert 7 in versions


def test_append_and_replace_section_actions_atomicity(tmp_path: Path) -> None:
    db = Database(tmp_path / "ops.db")
    db.init_db()

    repo = tmp_path / "proj"
    repo.mkdir()
    sec = db.create_section("Project", description="Existing")
    db.create_action(
        section_id=sec["id"],
        name="Edited Dev",
        category="frontend",
        start_cmd="npm run dev",
        cwd=str(repo),
    )

    # Non-existent section returns (None, 0) / None.
    assert db.append_actions_to_section(99999, []) == (None, 0)
    assert db.replace_section_actions(99999, []) is None

    # append_actions_to_section deduplicates existing/incoming duplicates and sets source_path.
    merged, added_count = db.append_actions_to_section(
        sec["id"],
        [
            {
                "name": "Duplicate Dev",
                "category": "frontend",
                "start_cmd": "npm run dev",
                "cwd": f"{repo}/",
            },
            {
                "name": "Build",
                "category": "custom",
                "start_cmd": "npm run build",
                "cwd": str(repo),
                "is_one_shot": True,
            },
            {
                "name": "Build Dup",
                "category": "custom",
                "start_cmd": "  npm run build  ",
                "cwd": str(repo),
            },
        ],
        source_path=str(repo),
    )
    assert added_count == 1
    assert merged is not None
    assert merged["source_path"] == str(repo)
    assert [a["name"] for a in merged["actions"]] == ["Edited Dev", "Build"]
    assert [a["sort_order"] for a in merged["actions"]] == [0, 1]

    # replace_section_actions validates BEFORE deleting so invalid input preserves existing actions.
    with pytest.raises(ValueError):
        db.replace_section_actions(
            sec["id"],
            [
                {
                    "name": "Valid",
                    "category": "custom",
                    "start_cmd": "echo ok",
                    "cwd": str(repo),
                },
                {
                    "name": "Invalid Category",
                    "category": "not_a_category",
                    "start_cmd": "echo bad",
                    "cwd": str(repo),
                },
            ],
        )

    after_failed = db.list_actions(sec["id"])
    assert [a["name"] for a in after_failed] == ["Edited Dev", "Build"]

    # Valid replace atomically swaps actions and updates metadata.
    replaced = db.replace_section_actions(
        sec["id"],
        [
            {
                "name": "Fresh Start",
                "category": "backend",
                "start_cmd": "python app.py",
                "cwd": str(repo),
            }
        ],
        name="Project V2",
        description=f"Imported from {repo}",
        source_path=str(repo),
    )
    assert replaced is not None
    assert replaced["name"] == "Project V2"
    assert replaced["source_path"] == str(repo)
    assert [a["name"] for a in replaced["actions"]] == ["Fresh Start"]


def test_repo_import_conflicts_and_rescan_api_end_to_end(tmp_path: Path) -> None:
    repo = tmp_path / "sample-repo"
    frontend = repo / "frontend"
    frontend.mkdir(parents=True)
    (repo / "package.json").write_text(
        json.dumps({"scripts": {"dev": "vite"}}),
        encoding="utf-8",
    )
    (frontend / "package.json").write_text(
        json.dumps({"scripts": {"dev": "vite", "build": "vite build"}}),
        encoding="utf-8",
    )

    db_path = tmp_path / "api.db"
    app = create_app(db_path=db_path)

    with TestClient(app) as client:
        # 1. Initial scan has no conflicts.
        scan1 = client.post("/api/repo/scan", json={"path": str(repo)})
        assert scan1.status_code == 200
        scan1_data = scan1.json()
        assert scan1_data["conflicts"] == []
        assert all(a["existing_in_section_ids"] == [] for a in scan1_data["actions"])

        # 2. Initial import persists source_path.
        imp1 = client.post(
            "/api/repo/import",
            json={
                "name": "sample-repo",
                "description": f"Imported from {scan1_data['repo_path']}",
                "source_path": scan1_data["repo_path"],
                "actions": scan1_data["actions"],
            },
        )
        assert imp1.status_code == 201
        sec1 = imp1.json()
        sec1_id = sec1["id"]
        assert sec1["source_path"] == str(repo.resolve())

        # Customize name of one imported action to verify add_diff preserves user edits.
        dev_action = next(
            a
            for a in sec1["actions"]
            if a["start_cmd"] == "npm run dev" and a["cwd"] == str(repo.resolve())
        )
        patch_res = client.patch(
            f"/api/actions/{dev_action['id']}",
            json={"name": "Custom Root Dev"},
        )
        assert patch_res.status_code == 200

        # 3. Second scan on same path reports exact_path conflict + existing_in_section_ids.
        scan2 = client.post("/api/repo/scan", json={"path": str(repo)})
        assert scan2.status_code == 200
        scan2_data = scan2.json()
        assert len(scan2_data["conflicts"]) == 1
        assert scan2_data["conflicts"][0]["section_id"] == sec1_id
        assert scan2_data["conflicts"][0]["relation"] == "exact_path"
        assert scan2_data["conflicts"][0]["diff_count"] == 0
        assert all(sec1_id in a["existing_in_section_ids"] for a in scan2_data["actions"])

        # 4. Scan on child subfolder reports parent_path conflict.
        scan_child = client.post("/api/repo/scan", json={"path": str(frontend)})
        assert scan_child.status_code == 200
        child_conflicts = scan_child.json()["conflicts"]
        assert any(
            c["section_id"] == sec1_id and c["relation"] == "parent_path"
            for c in child_conflicts
        )

        # 5. Scan on parent folder reports child_path conflict.
        scan_parent = client.post("/api/repo/scan", json={"path": str(tmp_path)})
        assert scan_parent.status_code == 200
        parent_conflicts = scan_parent.json()["conflicts"]
        assert any(
            c["section_id"] == sec1_id and c["relation"] == "child_path"
            for c in parent_conflicts
        )

        # 6. Manual section with same name triggers same_name conflict.
        other_repo = tmp_path / "other"
        other_repo.mkdir()
        (other_repo / "index.html").write_text("<html></html>\n", encoding="utf-8")
        client.post("/api/sections", json={"name": "other", "description": "manual"})
        scan_same_name = client.post("/api/repo/scan", json={"path": str(other_repo)})
        assert scan_same_name.status_code == 200
        assert scan_same_name.json()["conflicts"][0]["relation"] == "same_name"

        # 7. Rescan before adding new files reports new_count == 0.
        rescan1 = client.post(f"/api/sections/{sec1_id}/rescan")
        assert rescan1.status_code == 200
        r1 = rescan1.json()
        assert r1["new_count"] == 0
        assert r1["existing_count"] == len(sec1["actions"])
        assert all(a["already_exists"] is True for a in r1["actions"])

        # 8. Add a new static site inside repo and rescan again.
        docs_dir = repo / "docs"
        docs_dir.mkdir()
        (docs_dir / "index.html").write_text("<h1>Docs</h1>\n", encoding="utf-8")

        rescan2 = client.post(f"/api/sections/{sec1_id}/rescan")
        assert rescan2.status_code == 200
        r2 = rescan2.json()
        assert r2["new_count"] >= 1
        new_docs = [a for a in r2["actions"] if not a["already_exists"]]
        assert any("docs" in a["start_cmd"] for a in new_docs)

        # 9. Import mode=add_diff requires target_section_id and preserves user edits.
        bad_diff = client.post(
            "/api/repo/import",
            json={"name": "x", "mode": "add_diff", "actions": new_docs},
        )
        assert bad_diff.status_code == 400

        diff_res = client.post(
            "/api/repo/import",
            json={
                "name": "sample-repo",
                "source_path": r2["repo_path"],
                "mode": "add_diff",
                "target_section_id": sec1_id,
                "actions": r2["actions"],
            },
        )
        assert diff_res.status_code == 201
        diff_data = diff_res.json()
        assert diff_data["mode"] == "add_diff"
        assert diff_data["added_count"] == len(new_docs)
        names_after_diff = {a["name"] for a in diff_data["actions"]}
        assert "Custom Root Dev" in names_after_diff

        # 10. Import mode=override stops any running action in target section and replaces actions.
        sleep_cmd = f'"{sys.executable}" -c "import time; time.sleep(30)"'
        sleeper = client.post(
            f"/api/sections/{sec1_id}/actions",
            json={
                "name": "Long Sleeper",
                "category": "custom",
                "start_cmd": sleep_cmd,
                "cwd": str(repo),
            },
        ).json()
        start_res = client.post(f"/api/actions/{sleeper['id']}/start")
        assert start_res.status_code == 200

        override_res = client.post(
            "/api/repo/import",
            json={
                "name": "sample-repo-overridden",
                "source_path": r2["repo_path"],
                "mode": "override",
                "target_section_id": sec1_id,
                "actions": [
                    {
                        "name": "Only Action",
                        "category": "custom",
                        "start_cmd": "echo hi",
                        "cwd": str(repo),
                    }
                ],
            },
        )
        assert override_res.status_code == 201
        ov = override_res.json()
        assert ov["mode"] == "override"
        assert ov["name"] == "sample-repo-overridden"
        assert [a["name"] for a in ov["actions"]] == ["Only Action"]

        # 11. Import mode=create_new creates a separate section leaving original intact.
        new_sec_res = client.post(
            "/api/repo/import",
            json={
                "name": "sample-repo-copy",
                "source_path": r2["repo_path"],
                "mode": "create_new",
                "actions": [
                    {
                        "name": "Copy Action",
                        "category": "custom",
                        "start_cmd": "echo copy",
                        "cwd": str(repo),
                    }
                ],
            },
        )
        assert new_sec_res.status_code == 201
        copy_sec = new_sec_res.json()
        assert copy_sec["id"] != sec1_id
        assert [a["name"] for a in copy_sec["actions"]] == ["Copy Action"]

        # 12. Rescan errors on section without source_path and when dir is deleted.
        no_src_sec = client.post("/api/sections", json={"name": "No Source"}).json()
        res_no_src = client.post(f"/api/sections/{no_src_sec['id']}/rescan")
        assert res_no_src.status_code == 400

        missing_dir_sec = client.post(
            "/api/sections",
            json={"name": "Deleted Dir", "source_path": str(tmp_path / "gone")},
        ).json()
        res_gone = client.post(f"/api/sections/{missing_dir_sec['id']}/rescan")
        assert res_gone.status_code == 400
