"""Integration tests for Phase 4 Task 2: Agent REST API, /api/v1/llm/complete, audit & tokens."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from backend.main import create_app


def _make_client(
    tmp_path: Path,
    *,
    ollama_handler=None,
    external_handler=None,
) -> TestClient:
    ollama_transport = (
        httpx.MockTransport(ollama_handler) if ollama_handler is not None else None
    )
    external_transport = (
        httpx.MockTransport(external_handler) if external_handler is not None else None
    )
    app = create_app(
        db_path=tmp_path / "test.db",
        secrets_path=tmp_path / "secrets.json",
        ollama_transport=ollama_transport,
        external_transport=external_transport,
    )
    return TestClient(app)


def _get_tokens(client: TestClient) -> tuple[str, str]:
    loc = client.post("/api/tokens/reveal", json={"scope": "local"}).json()["token"]
    rem = client.post("/api/tokens/reveal", json={"scope": "remote"}).json()["token"]
    return loc, rem


def _seed_workspace_and_action(client: TestClient, workspace: Path) -> int:
    workspace.mkdir(parents=True, exist_ok=True)
    settings_resp = client.patch(
        "/api/llm/settings",
        json={"allowed_roots": [str(workspace)]},
    )
    assert settings_resp.status_code == 200

    sec_resp = client.post("/api/sections", json={"name": "Agent Tests"})
    assert sec_resp.status_code in (200, 201)
    section_id = sec_resp.json()["id"]

    act_resp = client.post(
        f"/api/sections/{section_id}/actions",
        json={
            "name": "Echo Hello",
            "start_cmd": "echo agent-ok",
            "cwd": str(workspace),
            "is_one_shot": True,
        },
    )
    assert act_resp.status_code in (200, 201)
    return int(act_resp.json()["id"])


def test_missing_and_invalid_token_rejected_and_audited(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        for path, method in (
            ("/api/v1/agent/health", "GET"),
            ("/api/v1/llm/complete", "POST"),
        ):
            fn = getattr(client, method.lower())
            kwargs: dict[str, Any] = {"json": {"prompt": "hi"}} if method == "POST" else {}
            r_missing = fn(path, **kwargs)
            assert r_missing.status_code == 401

            r_bad = fn(path, headers={"X-Desknit-Token": "dsk_loc_invalid"}, **kwargs)
            assert r_bad.status_code == 401

        audit = client.get("/api/audit", params={"status": "denied"}).json()["logs"]
        assert len(audit) >= 4
        assert all(row["status"] == "denied" for row in audit)


def test_x_desknit_token_and_bearer_header_both_work(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        loc, rem = _get_tokens(client)

        r1 = client.get("/api/v1/agent/health", headers={"X-Desknit-Token": loc})
        assert r1.status_code == 200
        assert r1.json()["ok"] is True
        assert r1.headers.get("cache-control") == "no-store"

        # Deprecated X-Tether-Token alias remains accepted for existing v1.0 clients.
        r_legacy = client.get("/api/v1/agent/health", headers={"X-Tether-Token": loc})
        assert r_legacy.status_code == 200
        assert r_legacy.json()["ok"] is True

        r_approvals = client.get("/api/approvals")
        assert r_approvals.status_code == 200
        assert r_approvals.headers.get("cache-control") == "no-store"

        r2 = client.get(
            "/api/v1/agent/health",
            headers={"Authorization": f"Bearer {rem}"},
        )
        assert r2.status_code == 200
        assert r2.json()["ok"] is True


def test_llm_complete_prompt_messages_no_chat_persistence_and_lifecycle_gates(
    tmp_path: Path,
) -> None:
    ollama_payloads: list[dict[str, Any]] = []

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path == "/api/generate":
            return httpx.Response(200, json={"done": True})
        if request.url.path == "/api/chat":
            ollama_payloads.append(body)
            return httpx.Response(
                200,
                json={
                    "model": "qwen2.5-coder:3b",
                    "message": {"role": "assistant", "content": "  pong  "},
                },
            )
        raise AssertionError(f"Unexpected Ollama request: {request.url}")

    with _make_client(tmp_path, ollama_handler=ollama_handler) as client:
        loc, rem = _get_tokens(client)

        # IDLE + auto_wake_for_agents=False -> 503 LLM_SLEEPING for both local & remote agents.
        r_sleep_loc = client.post(
            "/api/v1/llm/complete",
            headers={"X-Desknit-Token": loc},
            json={"prompt": "ping"},
        )
        assert r_sleep_loc.status_code == 503
        assert r_sleep_loc.json()["error_code"] == "LLM_SLEEPING"

        r_sleep_rem = client.post(
            "/api/v1/llm/complete",
            headers={"Authorization": f"Bearer {rem}"},
            json={"prompt": "ping"},
        )
        assert r_sleep_rem.status_code == 503
        assert r_sleep_rem.json()["error_code"] == "LLM_SLEEPING"

        # Enable auto_wake_for_agents -> wakes and succeeds with prompt format.
        client.patch("/api/llm/settings", json={"auto_wake_for_agents": True})
        r_prompt = client.post(
            "/api/v1/llm/complete",
            headers={"X-Desknit-Token": loc},
            json={
                "prompt": "ping",
                "system_prompt": "Be concise.",
                "temperature": 0.2,
                "max_tokens": 64,
            },
        )
        assert r_prompt.status_code == 200
        data = r_prompt.json()
        assert data["ok"] is True
        assert data["content"] == "pong"
        assert data["provider_mode"] == "ollama"
        assert data["choices"][0]["message"]["content"] == "pong"
        assert data["choices"][0]["finish_reason"] == "stop"

        # Verify empty tools list is omitted and max_tokens maps to options.num_predict.
        first = ollama_payloads[0]
        assert "tools" not in first
        assert first["options"]["num_predict"] == 64
        assert first["options"]["temperature"] == 0.2
        assert first["messages"][0] == {"role": "system", "content": "Be concise."}
        assert first["messages"][1] == {"role": "user", "content": "ping"}

        # Messages format also works and does not persist anything to chat_messages.
        r_msgs = client.post(
            "/api/v1/llm/complete",
            headers={"Authorization": f"Bearer {rem}"},
            json={
                "system_prompt": "Prepended system.",
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        assert r_msgs.status_code == 200
        assert r_msgs.json()["content"] == "pong"
        assert ollama_payloads[1]["messages"][0] == {
            "role": "system",
            "content": "Prepended system.",
        }

        chat_msgs = client.get("/api/chat/messages").json()["messages"]
        assert chat_msgs == []

        # OFF -> 503 LLM_DISABLED.
        client.post("/api/llm/toggle", json={"enabled": False})
        r_off = client.post(
            "/api/v1/llm/complete",
            headers={"X-Desknit-Token": loc},
            json={"prompt": "ping"},
        )
        assert r_off.status_code == 503
        assert r_off.json()["error_code"] == "LLM_DISABLED"


def test_llm_complete_external_omits_empty_tools_and_sets_max_tokens(
    tmp_path: Path,
) -> None:
    ext_payloads: list[dict[str, Any]] = []

    def external_handler(request: httpx.Request) -> httpx.Response:
        ext_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "model": "ext-model",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            },
        )

    with _make_client(tmp_path, external_handler=external_handler) as client:
        loc, _ = _get_tokens(client)
        client.patch(
            "/api/llm/settings",
            json={
                "provider_mode": "external",
                "external_base_url": "https://api.example.test/v1",
                "external_model_name": "ext-model",
                "external_api_key": "sk-test-external-key-1234",
            },
        )
        resp = client.post(
            "/api/v1/llm/complete",
            headers={"X-Desknit-Token": loc},
            json={"prompt": "hi", "max_tokens": 32},
        )
        assert resp.status_code == 200
        assert resp.json()["provider_mode"] == "external"
        assert "tools" not in ext_payloads[0]
        assert "tool_choice" not in ext_payloads[0]
        assert ext_payloads[0]["max_tokens"] == 32


def test_local_agent_full_capabilities_and_workspace_sandbox(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    with _make_client(tmp_path) as client:
        loc, _ = _get_tokens(client)
        headers = {"X-Desknit-Token": loc}
        action_id = _seed_workspace_and_action(client, workspace)

        assert client.get("/api/v1/agent/health", headers=headers).status_code == 200
        actions_resp = client.get("/api/v1/agent/actions", headers=headers)
        assert actions_resp.status_code == 200
        assert actions_resp.json()["ok"] is True
        assert any(
            a["id"] == action_id
            for s in actions_resp.json()["sections"]
            for a in s["actions"]
        )

        run_resp = client.post(f"/api/v1/agent/actions/{action_id}/run", headers=headers)
        assert run_resp.status_code == 200
        stop_resp = client.post(f"/api/v1/agent/actions/{action_id}/stop", headers=headers)
        assert stop_resp.status_code == 200
        logs_resp = client.get(
            f"/api/v1/agent/actions/{action_id}/logs",
            params={"tail": 20},
            headers=headers,
        )
        assert logs_resp.status_code == 200

        # Propose shell command queues PENDING without executing.
        marker = workspace / "should-not-exist.txt"
        prop_resp = client.post(
            "/api/v1/agent/propose",
            headers=headers,
            json={
                "command": f"touch {marker}",
                "cwd": str(workspace),
                "reason": "test",
            },
        )
        assert prop_resp.status_code == 200
        prop = prop_resp.json()
        assert prop["ok"] is True
        assert prop["status"] == "pending_approval"
        assert prop["approval"]["status"] == "PENDING"
        assert prop["approval"]["requester"] == "Local Agent"
        assert not marker.exists()

        # FS operations within allowed root work.
        assert client.post(
            "/api/v1/agent/fs",
            headers=headers,
            json={"operation": "create_dir", "path": str(workspace / "sub")},
        ).status_code == 200
        assert client.post(
            "/api/v1/agent/fs",
            headers=headers,
            json={
                "operation": "write_file",
                "path": str(workspace / "sub" / "hello.txt"),
                "content": "hello world",
            },
        ).status_code == 200
        read_resp = client.post(
            "/api/v1/agent/fs",
            headers=headers,
            json={"operation": "read_file", "path": str(workspace / "sub" / "hello.txt")},
        )
        assert read_resp.status_code == 200
        assert "hello world" in read_resp.json()["content"]
        assert client.post(
            "/api/v1/agent/fs",
            headers=headers,
            json={"operation": "list_dir", "path": str(workspace / "sub")},
        ).status_code == 200

        # FS outside allowed roots is still blocked (403).
        etc_resp = client.post(
            "/api/v1/agent/fs",
            headers=headers,
            json={"operation": "list_dir", "path": "/etc"},
        )
        assert etc_resp.status_code == 403

        # Delete queues PENDING approval without deleting the file.
        del_target = workspace / "sub" / "hello.txt"
        del_resp = client.post(
            "/api/v1/agent/delete",
            headers=headers,
            json={"path": str(del_target), "reason": "cleanup"},
        )
        assert del_resp.status_code == 200
        del_payload = del_resp.json()
        assert del_payload["status"] == "pending_approval"
        assert del_payload["approval"]["status"] == "PENDING"
        assert del_payload["approval"]["requester"] == "Local Agent"
        assert del_target.exists()


def test_remote_agent_rbac_allows_safe_ops_and_denies_fs_and_delete(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "ws"
    with _make_client(tmp_path) as client:
        _, rem = _get_tokens(client)
        headers = {"Authorization": f"Bearer {rem}"}
        action_id = _seed_workspace_and_action(client, workspace)

        assert client.get("/api/v1/agent/health", headers=headers).status_code == 200
        assert client.get("/api/v1/agent/actions", headers=headers).status_code == 200
        assert client.post(
            f"/api/v1/agent/actions/{action_id}/run", headers=headers
        ).status_code == 200
        assert client.post(
            f"/api/v1/agent/actions/{action_id}/stop", headers=headers
        ).status_code == 200
        assert client.get(
            f"/api/v1/agent/actions/{action_id}/logs", headers=headers
        ).status_code == 200

        prop_resp = client.post(
            "/api/v1/agent/propose",
            headers=headers,
            json={"command": "echo hi", "cwd": str(workspace), "reason": "remote"},
        )
        assert prop_resp.status_code == 200
        prop = prop_resp.json()
        assert prop["ok"] is True
        assert prop["status"] == "pending_approval"
        approval = prop["approval"]
        assert approval["status"] == "PENDING"
        assert approval["requester"] == "Remote Agent"

        get_app = client.get(
            f"/api/v1/agent/approvals/{approval['id']}", headers=headers
        )
        assert get_app.status_code == 200
        assert get_app.json()["ok"] is True
        assert get_app.json()["id"] == approval["id"]

        # Forbidden for Remote Agent.
        fs_resp = client.post(
            "/api/v1/agent/fs",
            headers=headers,
            json={"operation": "list_dir", "path": str(workspace)},
        )
        assert fs_resp.status_code == 403

        del_resp = client.post(
            "/api/v1/agent/delete",
            headers=headers,
            json={"path": str(workspace / "foo.txt"), "reason": "bad"},
        )
        assert del_resp.status_code == 403

        denied_logs = client.get(
            "/api/audit",
            params={"caller": "Remote Agent", "status": "denied"},
        ).json()["logs"]
        endpoints = {row["endpoint_or_tool"] for row in denied_logs}
        assert "POST /api/v1/agent/fs" in endpoints
        assert "POST /api/v1/agent/delete" in endpoints


def test_desktop_token_management_and_audit_filters(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        masked = client.get("/api/tokens")
        assert masked.status_code == 200
        m_data = masked.json()
        assert m_data["local_token_masked"]
        assert m_data["remote_token_masked"]
        assert m_data["mcp_http_url"].endswith("/mcp")

        old_local = client.post("/api/tokens/reveal", json={"scope": "local"}).json()["token"]
        assert client.get(
            "/api/v1/agent/health", headers={"X-Desknit-Token": old_local}
        ).status_code == 200

        regen = client.post("/api/tokens/regenerate", json={"scope": "local"})
        assert regen.status_code == 200
        new_local = regen.json()["token"]
        assert new_local != old_local

        # Old token immediately stops working.
        assert client.get(
            "/api/v1/agent/health", headers={"X-Desknit-Token": old_local}
        ).status_code == 401
        assert client.get(
            "/api/v1/agent/health", headers={"X-Desknit-Token": new_local}
        ).status_code == 200

        # Plaintext token must never appear in audit logs.
        user_logs = client.get(
            "/api/audit", params={"caller": "User", "status": "ok"}
        ).json()["logs"]
        assert any(row["endpoint_or_tool"] == "tokens.regenerate" for row in user_logs)
        serialized = json.dumps(user_logs)
        assert new_local not in serialized
        assert old_local not in serialized
