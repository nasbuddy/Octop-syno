"""Native DSM sessions must remain authoritative after the initial login."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocket
from starlette.responses import StreamingResponse
from starlette.websockets import WebSocketDisconnect

from octop.api.middleware.dsm_auth import DsmAuthMiddleware
from octop.infra.auth import dsm
from octop.infra.auth.tokens import PURPOSE_ACCESS, decode_token, sign_token
from octop.infra.errors import ErrorCode, OctopError
from tests.support.app import octop_client, write_octop_config
from tests.support.http import ASGIWebSocketSession

_HEADERS = {
    "Cookie": "id=alice-session",
    "Origin": "http://testserver",
    "X-Octop-DSM-Remote-Addr": "192.0.2.10",
    "X-Octop-DSM-Server-Addr": "192.0.2.20",
    "X-Octop-DSM-Server-Port": "5000",
    "X-Octop-DSM-Scheme": "http",
}


@pytest.fixture
async def dsm_env(tmp_octop_home, monkeypatch) -> AsyncIterator[Any]:
    monkeypatch.setenv("OCTOP_DSM_AUTH", "1")
    write_octop_config(tmp_octop_home, enable_api_docs=True)
    state = {"valid": True, "admin": True}

    def verify(context: dsm.DsmRequest) -> dsm.DsmIdentity:
        session_id = context.session_id()
        if not state["valid"]:
            raise OctopError(ErrorCode.AUTH_FAILED, "expired")
        if session_id == "alice-session":
            if context.syno_token != "synthetic-csrf":
                raise OctopError(ErrorCode.AUTH_FAILED, "missing DSM CSRF token")
            return dsm.DsmIdentity(state.get("username", "alice"), 1026, state["admin"])
        if session_id == "bob-session":
            return dsm.DsmIdentity("bob", 1027, False)
        raise OctopError(ErrorCode.AUTH_FAILED, "invalid")

    monkeypatch.setattr(dsm, "verify_session", verify)
    async with octop_client(tmp_octop_home, bind_database=False) as (client, server):
        assert server.database_bound
        assert not (tmp_octop_home / "octop-login.txt").exists()
        response = await client.get(
            "/api/auth/dsm/session", headers={**_HEADERS, "X-Syno-Token": "synthetic-csrf"}
        )
        assert response.status_code == 200, response.text
        auth = {**_HEADERS, "Authorization": f"Bearer {response.json()['access_token']}"}
        yield client, server, auth, state


async def test_dsm_bootstrap_reuses_identity_and_maps_administrators(dsm_env):
    client, server, auth, state = dsm_env
    me = (await client.get("/api/auth/me", headers=auth)).json()
    assert me["username"] == "alice"
    assert me["role"] == "admin"
    repeated = await client.get("/api/auth/dsm/session", headers=_HEADERS)
    assert repeated.json()["user_id"] == me["id"]
    assert server.user_manager.count() == 1
    state["admin"] = False
    downgraded = await client.get("/api/auth/me", headers=auth)
    assert downgraded.json()["role"] == "user"
    denied = await client.get("/api/users", headers=auth)
    assert denied.status_code == 403


async def test_dsm_provisions_private_nas_expert_once(dsm_env):
    client, server, auth, _ = dsm_env
    me = (await client.get("/api/auth/me", headers=auth)).json()
    rows = server.services.repos.connector_repo.list_by_user(me["id"])
    assert len(rows) == 1
    connector = rows[0]
    assert connector.kind == "synology-nas"
    assert connector.display_name == "群辉NAS"
    assert connector.shared is False
    agents = (await client.get("/api/agents", headers=auth)).json()
    assert len(agents) == 1
    assert agents[0]["template_name"] == "synology-nas"
    assert agents[0]["mcp_servers"] == [connector.mcp_server_name]
    assert agents[0]["user_id"] == me["id"]
    await client.get("/api/auth/dsm/session", headers=auth)
    assert len(server.services.repos.connector_repo.list_by_user(me["id"])) == 1
    assert len((await client.get("/api/agents", headers=auth)).json()) == 1


@pytest.mark.parametrize(
    ("previous_name", "expected_name"),
    [("本机群晖 NAS", "群辉NAS"), ("Local Synology NAS", "群辉NAS"), ("我的 NAS", "我的 NAS")],
)
async def test_dsm_updates_only_legacy_connector_names(dsm_env, previous_name, expected_name):
    client, server, auth, _ = dsm_env
    me = (await client.get("/api/auth/me", headers=auth)).json()
    repo = server.services.repos.connector_repo
    original = repo.get_by_user_kind(me["id"], "synology-nas")
    assert original is not None
    repo.update_metadata(original.instance_id, display_name=previous_name)

    response = await client.get("/api/auth/dsm/session", headers=auth)

    assert response.status_code == 200
    updated = repo.get(original.instance_id)
    assert updated is not None and updated.display_name == expected_name
    assert updated.mcp_server_name == original.mcp_server_name


async def test_dsm_default_expert_failure_does_not_block_login(dsm_env, monkeypatch, caplog):
    client, server, auth, _ = dsm_env
    monkeypatch.setattr(
        server.native_synology,
        "ensure_defaults",
        AsyncMock(side_effect=RuntimeError("private-credential-sentinel")),
    )
    response = await client.get("/api/auth/dsm/session", headers=auth)
    assert response.status_code == 200
    assert response.json()["access_token"]
    assert (await client.get("/api/auth/me", headers=auth)).status_code == 200
    assert "failure=RuntimeError" in caplog.text
    assert "private-credential-sentinel" not in caplog.text


async def test_dsm_default_expert_preserves_an_existing_same_name(dsm_env):
    client, server, auth, _ = dsm_env
    me = (await client.get("/api/auth/me", headers=auth)).json()
    existing = server.app_runtime.agent_registry.list_rows()[0]
    server.services.repos.agent_repo.update_config(existing.agent_id, template_name="custom-nas")
    server.services.settings_repo.delete(f"synology.defaults.{me['id']}")
    response = await client.get("/api/auth/dsm/session", headers=auth)
    assert response.status_code == 200
    rows = server.app_runtime.agent_registry.list_rows()
    assert len(rows) == 2
    assert {row.name for row in rows} == {"群晖管家", "群晖管家 (2)"}
    kept = server.services.repos.agent_repo.get(existing.agent_id)
    assert kept.name == "群晖管家" and kept.template_name == "custom-nas"
    assert len(server.services.repos.connector_repo.list_by_user(me["id"])) == 1


async def test_native_nas_session_supports_unicode_dsm_names(dsm_env):
    client, server, auth, state = dsm_env
    state["username"] = "群晖用户"
    response = await client.get("/api/auth/dsm/session", headers=auth)
    assert response.status_code == 200
    user_id = response.json()["user_id"]
    session = await server.native_synology._session(user_id)
    assert session.identity.username == "群晖用户"


async def test_native_nas_connector_cannot_be_shared(dsm_env):
    client, server, auth, _ = dsm_env
    me = (await client.get("/api/auth/me", headers=auth)).json()
    connector = server.services.repos.connector_repo.list_by_user(me["id"])[0]
    response = await client.patch(
        f"/api/connector-instances/{connector.instance_id}", headers=auth, json={"shared": True}
    )
    assert response.status_code == 403
    assert server.services.repos.connector_repo.get(connector.instance_id).shared is False


async def test_native_nas_runtime_uses_only_owners_live_session(dsm_env, monkeypatch):
    import json
    from urllib.parse import parse_qs

    import httpx

    from octop._vendor.nas_local_mcp import nas_mcp
    from octop.infra.connectors import synology
    from octop.infra.connectors.service import ConnectorService

    client, server, auth, state = dsm_env
    nas_mcp.CACHE.clear()
    calls = []

    def request(req):
        fields = parse_qs(req.content.decode())
        api = fields["api"][0]
        calls.append((api, fields))
        if api == "SYNO.API.Info":
            data = {
                name: {"path": "entry.cgi", "minVersion": 1, "maxVersion": 2}
                for name in (
                    "SYNO.FileStation.Info",
                    "SYNO.Core.System",
                    "SYNO.FileStation.CreateFolder",
                    "SYNO.Core.Package.Installation",
                )
            }
        else:
            assert fields["_sid"] == ["alice-session"]
            assert fields["SynoToken"] == ["synthetic-csrf"]
            data = {"model": "simulated NAS"}
        return httpx.Response(200, json={"success": True, "data": data})

    monkeypatch.setattr(synology, "_NativeTransport", lambda _context: httpx.MockTransport(request))
    me = (await client.get("/api/auth/me", headers=auth)).json()
    connector = server.services.repos.connector_repo.list_by_user(me["id"])[0]
    service = ConnectorService(
        repo=server.services.repos.connector_repo,
        secret_repo=server.services.secret_repo,
        settings_repo=server.services.settings_repo,
        config=server.services.config,
    )
    creds = service.decrypt(connector.instance_id)
    endpoint = (
        f"/api/internal/mcp/synology-nas/{connector.instance_id}?token={creds['internal_token']}"
    )

    async def call(name, arguments=None):
        response = await client.post(
            endpoint,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}},
            },
        )
        assert response.status_code == 200
        return response.json()["result"]

    listed = await client.post(endpoint, json={"id": 1, "method": "tools/list"})
    assert len(listed.json()["result"]["tools"]) == 10
    resources = await client.post(endpoint, json={"id": 1, "method": "resources/list"})
    assert len(resources.json()["result"]["resources"]) == 1
    prompts = await client.post(endpoint, json={"id": 1, "method": "prompts/list"})
    assert len(prompts.json()["result"]["prompts"]) == 1
    capabilities = await client.post(
        endpoint,
        json={"id": 1, "method": "resources/read", "params": {"uri": "nas://capabilities"}},
    )
    assert "alice-session" not in capabilities.text
    assert "native DSM session" in capabilities.text
    status = await call("nas_status")
    assert status["isError"] is False
    assert json.loads(status["content"][0]["text"])["authenticated"] is True
    preview = await call(
        "nas_operate", {"name": "files.mkdir", "params": {"folder_path": "/share", "name": "new"}}
    )
    assert preview["isError"] is False
    assert not any(api == "SYNO.FileStation.CreateFolder" for api, _ in calls)
    written = await call(
        "nas_operate",
        {
            "name": "files.mkdir",
            "params": {"folder_path": "/share", "name": "new"},
            "execute": True,
        },
    )
    assert written["isError"] is False
    assert sum(api == "SYNO.FileStation.CreateFolder" for api, _ in calls) == 1
    assert "alice-session" not in json.dumps(written)
    assert "synthetic-csrf" not in json.dumps(written)
    package_params = {
        "id": "Demo",
        "url": "https://packages.invalid/Demo.spk",
        "checksum": "a" * 32,
        "filesize": 12345,
        "volume_path": "/volume2",
    }
    package_preview = await call(
        "nas_operate", {"name": "packages.install", "params": package_params}
    )
    assert package_preview["isError"] is False
    assert not any(api == "SYNO.Core.Package.Installation" for api, _ in calls)
    package_written = await call(
        "nas_operate", {"name": "packages.install", "params": package_params, "execute": True}
    )
    assert package_written["isError"] is False
    requests = [fields for api, fields in calls if api == "SYNO.Core.Package.Installation"]
    assert len(requests) == 1
    assert requests[0]["name"] == ['"Demo"']
    assert requests[0]["check_codesign"] == ["true"]
    assert requests[0]["force"] == ["false"]
    assert "alice-session" not in json.dumps(package_written)
    before = len(calls)
    state["valid"] = False
    denied = await call("nas_operate", {"name": "system.info"})
    assert denied["isError"] is True
    assert len(calls) == before
    assert not server.native_synology._sessions
    nas_mcp.CACHE.clear()


async def test_native_note_create_preview_and_verified_save_use_the_dsm_session(
    dsm_env, monkeypatch
):
    import json
    from urllib.parse import parse_qs

    import httpx

    from octop._vendor.nas_local_mcp import nas_mcp
    from octop.infra.connectors import synology
    from octop.infra.connectors.service import ConnectorService

    client, server, auth, _ = dsm_env
    await client.patch("/api/auth/me", headers=auth, json={"locale": "zh"})
    me = (await client.get("/api/auth/me", headers=auth)).json()
    note = {
        "object_id": "new-note",
        "parent_id": "book-1",
        "title": "新笔记",
        "content": "",
        "brief": "",
        "ver": "v1",
        "attachment": {},
        "tag": [],
    }
    calls = []

    def request(request):
        fields = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        method = fields["method"]
        if fields["api"] == "SYNO.API.Info":
            data = {
                "SYNO.NoteStation.Note": {"path": "entry.cgi", "minVersion": 1, "maxVersion": 3}
            }
        else:
            assert fields["_sid"] == "alice-session"
            assert request.headers["Cookie"] == "id=alice-session"
            calls.append(method)
            if method == "set":
                assert json.loads(fields["ver"]) == "v1"
                assert json.loads(fields["check_conflict"]) is True
                note.update(
                    content=json.loads(fields["content"]),
                    brief=json.loads(fields["brief"]),
                    ver="v2",
                )
            data = {"object_id": note["object_id"]} if method == "create" else note.copy()
        return httpx.Response(200, json={"success": True, "data": data})

    nas_mcp.CACHE.clear()
    monkeypatch.setattr(synology, "_NativeTransport", lambda _context: httpx.MockTransport(request))
    connector = server.services.repos.connector_repo.list_by_user(me["id"])[0]
    service = ConnectorService(
        repo=server.services.repos.connector_repo,
        secret_repo=server.services.secret_repo,
        settings_repo=server.services.settings_repo,
        config=server.services.config,
    )
    token = service.decrypt(connector.instance_id)["internal_token"]
    endpoint = f"/api/internal/mcp/synology-nas/{connector.instance_id}?token={token}"

    async def call(execute=False):
        response = await client.post(
            endpoint,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "nas_operate",
                    "arguments": {
                        "name": "notes.create",
                        "params": {
                            "parent_id": "book-1",
                            "title": "新笔记",
                            "content": "<p>正文</p>",
                        },
                        "execute": execute,
                    },
                },
            },
        )
        assert response.status_code == 200
        result = response.json()["result"]
        assert not result["isError"]
        assert "alice-session" not in json.dumps(result)
        return json.loads(result["content"][0]["text"])

    preview = await call()
    assert preview["status"] == "preview" and not calls
    saved = await call(execute=True)
    assert saved["verified"] and saved["note"]["content"] == "<p>正文</p>"
    assert "已回读" in saved["message"]
    assert calls == ["create", "get", "set", "get"]
    nas_mcp.CACHE.clear()


async def test_native_note_update_verifies_save_and_guards_version_conflict(dsm_env, monkeypatch):
    import json
    from urllib.parse import parse_qs

    import httpx

    from octop._vendor.nas_local_mcp import nas_mcp
    from octop.infra.connectors import synology
    from octop.infra.connectors.service import ConnectorService

    client, server, auth, _ = dsm_env
    await client.patch("/api/auth/me", headers=auth, json={"locale": "zh"})
    me = (await client.get("/api/auth/me", headers=auth)).json()
    note: dict[str, Any] = {
        "object_id": "note-42",
        "parent_id": "book-1",
        "title": "旧标题",
        "content": "<p>旧正文</p>",
        "brief": "旧正文",
        "ver": "v1",
        "attachment": {"a1": {"name": "doc.pdf"}},
        "tag": ["t1"],
    }
    calls: list[str] = []

    def request(req: httpx.Request) -> httpx.Response:
        fields = {key: values[0] for key, values in parse_qs(req.content.decode()).items()}
        method = fields["method"]
        if fields["api"] == "SYNO.API.Info":
            data: Any = {
                "SYNO.NoteStation.Note": {"path": "entry.cgi", "minVersion": 1, "maxVersion": 3}
            }
        else:
            assert fields["_sid"] == "alice-session"
            calls.append(method)
            if method == "set":
                assert json.loads(fields["ver"]) == note["ver"]
                assert json.loads(fields["check_conflict"]) is True
                if "title" in fields:
                    note["title"] = json.loads(fields["title"])
                if "content" in fields:
                    note["content"] = json.loads(fields["content"])
                if "brief" in fields:
                    note["brief"] = json.loads(fields["brief"])
                if "tag" in fields:
                    note["tag"] = json.loads(fields["tag"])[0]
                note["ver"] = "v2"
            data = note.copy()
        return httpx.Response(200, json={"success": True, "data": data})

    nas_mcp.CACHE.clear()
    monkeypatch.setattr(synology, "_NativeTransport", lambda _context: httpx.MockTransport(request))
    connector = server.services.repos.connector_repo.list_by_user(me["id"])[0]
    service = ConnectorService(
        repo=server.services.repos.connector_repo,
        secret_repo=server.services.secret_repo,
        settings_repo=server.services.settings_repo,
        config=server.services.config,
    )
    token = service.decrypt(connector.instance_id)["internal_token"]
    endpoint = f"/api/internal/mcp/synology-nas/{connector.instance_id}?token={token}"

    async def call(params: dict[str, Any], execute: bool = False) -> dict[str, Any]:
        response = await client.post(
            endpoint,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "nas_operate",
                    "arguments": {"name": "notes.update", "params": params, "execute": execute},
                },
            },
        )
        assert response.status_code == 200
        result = response.json()["result"]
        assert not result["isError"]
        return json.loads(result["content"][0]["text"])

    stale = await call({"object_id": "note-42", "ver": "v0", "title": "冲突"}, execute=True)
    assert stale["status"] == "conflict" and stale["current_ver"] == "v1"
    assert calls == ["get"]

    calls.clear()
    preview = await call(
        {
            "object_id": "note-42",
            "ver": "v1",
            "title": "新标题",
            "content": "<p>更新正文</p>",
            "tag_ids": ["t1", "t2"],
        },
        execute=False,
    )
    assert preview["status"] == "preview" and calls == ["get"]

    calls.clear()
    saved = await call(
        {
            "object_id": "note-42",
            "ver": "v1",
            "title": "新标题",
            "content": "<p>更新正文</p>",
            "tag_ids": ["t1", "t2"],
        },
        execute=True,
    )
    assert saved["verified"] is True
    assert saved["note"]["title"] == "新标题"
    assert saved["note"]["content"] == "<p>更新正文</p>"
    assert saved["note"]["tag"] == ["t1", "t2"]
    assert saved["note"]["attachment"] == {"a1": {"name": "doc.pdf"}}
    assert calls == ["get", "set", "get"]
    nas_mcp.CACHE.clear()


async def test_native_calendar_read_create_update_and_conflict(dsm_env, monkeypatch):
    import json
    from urllib.parse import parse_qs

    import httpx

    from octop._vendor.nas_local_mcp import nas_mcp
    from octop.infra.connectors import synology
    from octop.infra.connectors.service import ConnectorService

    client, server, auth, _ = dsm_env
    await client.patch("/api/auth/me", headers=auth, json={"locale": "zh"})
    me = (await client.get("/api/auth/me", headers=auth)).json()
    events: dict[int, dict[str, Any]] = {}
    calls: list[tuple[str, str]] = []

    def request(req: httpx.Request) -> httpx.Response:
        fields = {key: values[0] for key, values in parse_qs(req.content.decode()).items()}
        api = fields["api"]
        method = fields["method"]
        if api == "SYNO.API.Info":
            data: Any = {
                "SYNO.Cal.Cal": {"path": "entry.cgi", "minVersion": 1, "maxVersion": 2},
                "SYNO.Cal.Event": {"path": "entry.cgi", "minVersion": 1, "maxVersion": 5},
                "SYNO.Cal.Setting": {"path": "entry.cgi", "minVersion": 1, "maxVersion": 2},
                "SYNO.Cal.Timezone": {"path": "entry.cgi", "minVersion": 1, "maxVersion": 1},
            }
            return httpx.Response(200, json={"success": True, "data": data})
        assert fields["_sid"] == "alice-session"
        calls.append((api, method))
        if api == "SYNO.Cal.Cal" and method == "list":
            assert fields["is_evt"] == "true"
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {"list": [{"cal_id": "/alice/home/", "cal_displayname": "我的日历"}]},
                },
            )
        if api == "SYNO.Cal.Event" and method == "create":
            assert fields["version"] == "5"
            evt_id = 101
            events[evt_id] = {
                "evt_id": evt_id,
                "dav_etag": "etag-1",
                "cal_id": json.loads(fields["cal_id"]),
                "original_cal_id": json.loads(fields["original_cal_id"]),
                "summary": json.loads(fields["summary"]),
                "description": json.loads(fields["description"]),
                "color": json.loads(fields["color"]),
                "is_all_day": json.loads(fields["is_all_day"]),
                "tz_id": json.loads(fields["tz_id"]),
                "dtstart": json.loads(fields["dtstart"]),
                "dtend": json.loads(fields["dtend"]),
                "is_repeat_evt": json.loads(fields["is_repeat_evt"]),
                "participant": json.loads(fields["participant"]),
                "notify_setting": json.loads(fields["notify_setting"]),
                "location_info": json.loads(fields["location_info"]),
            }
            return httpx.Response(200, json={"success": True, "data": {"evt_id": evt_id}})
        if api == "SYNO.Cal.Event" and method == "get":
            evt_id = json.loads(fields["evt_id"])
            return httpx.Response(200, json={"success": True, "data": events[evt_id].copy()})
        if api == "SYNO.Cal.Event" and method == "set":
            assert fields["version"] == "5"
            evt_id = json.loads(fields["evt_id"])
            stored = events[evt_id]
            assert json.loads(fields["dav_etag"]) == stored["dav_etag"]
            for key in (
                "cal_id",
                "original_cal_id",
                "summary",
                "description",
                "color",
                "is_all_day",
                "tz_id",
                "dtstart",
                "dtend",
                "is_repeat_evt",
                "participant",
                "notify_setting",
                "location_info",
            ):
                if key in fields:
                    stored[key] = json.loads(fields[key])
            stored["dav_etag"] = "etag-2"
            return httpx.Response(200, json={"success": True, "data": {"evt_id": evt_id}})
        return httpx.Response(200, json={"success": False, "error": {"code": 103}})

    nas_mcp.CACHE.clear()
    monkeypatch.setattr(synology, "_NativeTransport", lambda _context: httpx.MockTransport(request))
    connector = server.services.repos.connector_repo.list_by_user(me["id"])[0]
    service = ConnectorService(
        repo=server.services.repos.connector_repo,
        secret_repo=server.services.secret_repo,
        settings_repo=server.services.settings_repo,
        config=server.services.config,
    )
    token = service.decrypt(connector.instance_id)["internal_token"]
    endpoint = f"/api/internal/mcp/synology-nas/{connector.instance_id}?token={token}"

    async def call(
        name: str, params: dict[str, Any] | None = None, execute: bool = False
    ) -> dict[str, Any]:
        response = await client.post(
            endpoint,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "nas_operate",
                    "arguments": {"name": name, "params": params or {}, "execute": execute},
                },
            },
        )
        assert response.status_code == 200
        result = response.json()["result"]
        assert not result["isError"]
        assert "alice-session" not in json.dumps(result)
        return json.loads(result["content"][0]["text"])

    listed = await call("calendar.list")
    assert listed["data"]["list"][0]["cal_id"] == "/alice/home/"

    bad = await call(
        "calendar.create",
        {
            "cal_id": "/alice/home/",
            "summary": "缺时区",
            "dtstart": 1735689600,
            "dtend": 1735693200,
        },
        execute=True,
    )
    assert bad["status"] == "invalid"

    create_params = {
        "cal_id": "/alice/home/",
        "summary": "项目评审",
        "description": "讨论 Q1 路线图",
        "dtstart": 1735689600,
        "dtend": 1735693200,
        "tz_id": "Asia/Shanghai",
        "location": "会议室 A",
        "notify_setting": [{"type": "popup", "before": 15}],
    }
    calls.clear()
    preview = await call("calendar.create", create_params, execute=False)
    assert preview["status"] == "preview" and not calls

    created = await call("calendar.create", create_params, execute=True)
    assert created["verified"] is True
    assert created["evt_id"] == 101
    assert created["event"]["summary"] == "项目评审"
    assert created["event"]["location_info"]["name"] == "会议室 A"
    assert calls == [("SYNO.Cal.Event", "create"), ("SYNO.Cal.Event", "get")]

    calls.clear()
    conflict = await call(
        "calendar.update",
        {"evt_id": 101, "dav_etag": "wrong-etag", "summary": "冲突修改"},
        execute=True,
    )
    assert conflict["status"] == "conflict" and conflict["current_dav_etag"] == "etag-1"
    assert calls == [("SYNO.Cal.Event", "get")]

    calls.clear()
    update_preview = await call(
        "calendar.update",
        {"evt_id": 101, "dav_etag": "etag-1", "summary": "项目终审", "dtend": 1735696800},
        execute=False,
    )
    assert update_preview["status"] == "preview" and calls == [("SYNO.Cal.Event", "get")]

    calls.clear()
    updated = await call(
        "calendar.update",
        {"evt_id": 101, "dav_etag": "etag-1", "summary": "项目终审", "dtend": 1735696800},
        execute=True,
    )
    assert updated["verified"] is True
    assert updated["event"]["summary"] == "项目终审"
    assert updated["event"]["dtend"] == 1735696800
    assert updated["event"]["description"] == "讨论 Q1 路线图"
    assert updated["event"]["notify_setting"] == [{"type": "popup", "before": 15}]
    assert updated["event"]["location_info"]["name"] == "会议室 A"
    assert calls == [
        ("SYNO.Cal.Event", "get"),
        ("SYNO.Cal.Event", "set"),
        ("SYNO.Cal.Event", "get"),
    ]
    nas_mcp.CACHE.clear()


async def test_dsm_nas_defaults_are_separate_for_each_user(dsm_env):
    client, server, auth, _ = dsm_env
    me = (await client.get("/api/auth/me", headers=auth)).json()
    bob_headers = {**_HEADERS, "Cookie": "id=bob-session"}
    boot = await client.get("/api/auth/dsm/session", headers=bob_headers)
    assert boot.status_code == 200
    bob_id = boot.json()["user_id"]
    alice = server.services.repos.connector_repo.list_by_user(me["id"])[0]
    bob = server.services.repos.connector_repo.list_by_user(bob_id)[0]
    assert alice.instance_id != bob.instance_id
    assert not alice.shared and not bob.shared
    bob_auth = {**bob_headers, "Authorization": f"Bearer {boot.json()['access_token']}"}
    agents = (await client.get("/api/agents", headers=bob_auth)).json()
    assert len(agents) == 1
    assert agents[0]["mcp_servers"] == [bob.mcp_server_name]
    assert agents[0]["user_id"] == bob_id


async def test_dsm_logout_invalidates_existing_token(dsm_env):
    client, _, auth, state = dsm_env
    assert (await client.get("/api/auth/me", headers=auth)).status_code == 200
    state["valid"] = False
    denied = await client.get("/api/auth/me", headers=auth)
    assert denied.status_code == 401
    assert denied.headers["cache-control"] == "no-store"


async def test_dsm_account_switch_rejects_old_tab_before_write(dsm_env):
    client, _, auth, _ = dsm_env
    switched = {**auth, "Cookie": "id=bob-session"}
    denied = await client.patch(
        "/api/auth/me", headers=switched, json={"display_name": "stale tab write"}
    )
    assert denied.status_code == 401
    boot = await client.get("/api/auth/dsm/session", headers=switched)
    bob_auth = {**switched, "Authorization": f"Bearer {boot.json()['access_token']}"}
    me = (await client.get("/api/auth/me", headers=bob_auth)).json()
    assert me["username"] == "bob"
    assert me["role"] == "user"
    assert me["display_name"] != "stale tab write"


async def test_dsm_rejects_regular_jwt_and_forged_identity_headers(dsm_env):
    client, server, auth, _ = dsm_env
    me = (await client.get("/api/auth/me", headers=auth)).json()
    token = sign_token(
        server.services.secret_repo.get("jwt"),
        sub=me["id"],
        uname="alice",
        role="admin",
        purpose=PURPOSE_ACCESS,
    )
    forged = {**auth, "Authorization": f"Bearer {token}", "X-Remote-User": "alice"}
    assert (await client.get("/api/auth/me", headers=forged)).status_code == 401
    forged.pop("Cookie")
    assert (await client.get("/api/auth/dsm/session", headers=forged)).status_code == 401


@pytest.mark.parametrize("regular_jwt", [False, True])
async def test_dsm_rejects_unstripped_proxy_prefix(dsm_env, regular_jwt):
    client, server, auth, _ = dsm_env
    app = client._octop_app
    assert app.root_path == "/octop"
    assert app.user_middleware[0].cls is DsmAuthMiddleware
    headers = {}
    if regular_jwt:
        payload = decode_token(
            server.services.secret_repo.get("jwt"), auth["Authorization"].removeprefix("Bearer ")
        )
        token = sign_token(
            server.services.secret_repo.get("jwt"),
            sub=payload["sub"],
            uname=payload["uname"],
            role=payload["role"],
            purpose=PURPOSE_ACCESS,
        )
        headers["Authorization"] = f"Bearer {token}"
    for method, path in (
        ("GET", "/octop/api/auth/me"),
        ("POST", "/octop/api/auth/login"),
        ("GET", "/octop"),
        ("GET", "/octop/api/health"),
    ):
        denied = await client.request(
            method,
            path,
            headers=headers,
            json={"username": "legacy", "password": "unused"} if method == "POST" else None,
            follow_redirects=False,
        )
        assert denied.status_code == 404
        assert denied.json()["error"]["code"] == "AUTH_FAILED"
        assert denied.headers["cache-control"] == "no-store"
    assert (await client.get("/api/auth/me", headers=headers)).status_code == 401
    assert (await client.get("/api/auth/me", headers=auth)).status_code == 200
    assert (await client.get("/api/health")).status_code == 200


async def test_dsm_rejects_unstripped_websocket_prefix(dsm_env):
    client, _, auth, _ = dsm_env
    app = client._octop_app

    @app.websocket("/api/dsm-prefix-test")
    async def accept(websocket: WebSocket):
        await websocket.accept()
        await websocket.close()

    async def with_headers(scope, receive, send):
        scope["headers"] += [(k.lower().encode(), v.encode()) for k, v in _HEADERS.items()]
        await app(scope, receive, send)

    token = auth["Authorization"].removeprefix("Bearer ")
    ws = ASGIWebSocketSession(with_headers, f"/octop/api/dsm-prefix-test?token={token}")
    try:
        with pytest.raises(WebSocketDisconnect) as error:
            await ws.connect()
        assert error.value.code == 4001
    finally:
        await ws.close()


@pytest.mark.parametrize("origin", [None, "http://attacker.invalid", "null"])
async def test_dsm_csrf_cannot_change_profile(dsm_env, origin):
    client, _, auth, _ = dsm_env
    headers = {**auth}
    headers.pop("Origin")
    if origin is not None:
        headers["Origin"] = origin
    denied = await client.patch(
        "/api/auth/me", headers=headers, json={"display_name": "cross-site"}
    )
    assert denied.status_code == 401


async def test_dsm_cross_origin_cannot_read_bootstrap_token(dsm_env):
    client, _, _, _ = dsm_env
    response = await client.get(
        "/api/auth/dsm/session",
        headers={**_HEADERS, "Origin": "https://attacker.invalid"},
    )
    assert response.status_code == 401


async def test_dsm_renewed_token_keeps_session_binding(dsm_env):
    client, server, auth, _ = dsm_env
    secret = server.services.secret_repo.get("jwt")
    payload = decode_token(secret, auth["Authorization"].removeprefix("Bearer "))
    short = sign_token(
        secret,
        sub=payload["sub"],
        uname=payload["uname"],
        role=payload["role"],
        purpose=PURPOSE_ACCESS,
        ttl_seconds=30,
        dsm_session=payload["dsm_session"],
    )
    response = await client.get(
        "/api/auth/me", headers={**auth, "Authorization": f"Bearer {short}"}
    )
    assert response.status_code == 200
    renewed = response.headers["x-octop-access-token"]
    assert decode_token(secret, renewed)["dsm_session"] == payload["dsm_session"]


@pytest.mark.parametrize("change", ["logout", "demotion"])
async def test_dsm_invalidates_idle_websocket(dsm_env, monkeypatch, change):
    client, _, auth, state = dsm_env
    monkeypatch.setattr("octop.api.middleware.dsm_auth._RECHECK_SECONDS", 0.02)
    app = client._octop_app

    @app.websocket("/api/dsm-test")
    async def echo(websocket: WebSocket):
        await websocket.accept()
        while True:
            value = await websocket.receive_text()
            await websocket.send_json({"echo": value})

    async def with_headers(scope, receive, send):
        scope["headers"] += [(k.lower().encode(), v.encode()) for k, v in _HEADERS.items()]
        await app(scope, receive, send)

    token = auth["Authorization"].removeprefix("Bearer ")
    ws = ASGIWebSocketSession(with_headers, f"/api/dsm-test?token={token}")
    try:
        await ws.connect()
        await ws.send_json({"hello": "world"})
        assert (await ws.receive_json())["echo"]
        state["valid" if change == "logout" else "admin"] = False
        with pytest.raises(WebSocketDisconnect) as error:
            await ws.receive_json(timeout=2)
        assert error.value.code == 4001
    finally:
        await ws.close()


async def test_dsm_never_merges_local_account_by_name(dsm_env):
    client, server, _, _ = dsm_env
    local = await server.user_manager.create(username="bob", password="TestPass12", role="admin")
    response = await client.get(
        "/api/auth/dsm/session", headers={**_HEADERS, "Cookie": "id=bob-session"}
    )
    assert response.status_code == 200
    assert response.json()["user_id"] != local.id
    assert server.user_manager.get("bob").is_admin
    auth = {
        **_HEADERS,
        "Cookie": "id=bob-session",
        "Authorization": f"Bearer {response.json()['access_token']}",
    }
    me = (await client.get("/api/auth/me", headers=auth)).json()
    assert me["username"] == "bob_2"
    assert me["role"] == "user"


async def test_dsm_first_user_must_be_nas_administrator(tmp_octop_home, monkeypatch):
    monkeypatch.setenv("OCTOP_DSM_AUTH", "1")
    monkeypatch.setattr(dsm, "verify_session", lambda _: dsm.DsmIdentity("bob", 1027, False))
    async with octop_client(tmp_octop_home) as (client, server):
        response = await client.get("/api/auth/dsm/session", headers=_HEADERS)
        assert response.status_code == 403
        assert server.user_manager.count() == 0


async def test_dsm_logout_closes_an_idle_http_stream(dsm_env, monkeypatch):
    client, _, auth, state = dsm_env
    monkeypatch.setattr("octop.api.middleware.dsm_auth._RECHECK_SECONDS", 0.02)
    started = asyncio.Event()
    app = client._octop_app

    @app.get("/api/dsm-stream")
    async def stream():
        async def events():
            yield b"data: first\n\n"
            started.set()
            await asyncio.Future()

        return StreamingResponse(events(), media_type="text/event-stream")

    app.router.routes.insert(0, app.router.routes.pop())  # Before the SPA catch-all.
    task = asyncio.create_task(client.get("/api/dsm-stream", headers=auth))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        state["valid"] = False
        response = await asyncio.wait_for(task, timeout=2)
        assert response.content == b"data: first\n\n"
    finally:
        task.cancel()


async def test_dsm_docs_use_same_origin_prefix_and_typed_session_schema(dsm_env):
    client, _, _, _ = dsm_env
    docs = await client.get("/api/docs", headers=_HEADERS)
    assert docs.status_code == 200
    assert "/octop/api/openapi.json" in docs.text
    schema = await client.get("/api/openapi.json", headers=_HEADERS)
    assert schema.status_code == 200
    assert {"url": "/octop"} in schema.json()["servers"]
    operation = schema.json()["paths"]["/api/auth/dsm/session"]["get"]
    assert operation["summary"]
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/DsmSessionResponse"
    }


async def test_dsm_download_requires_live_session_and_same_owner(dsm_env):
    client, _, auth, state = dsm_env
    response = await client.post(
        "/api/downloads/link",
        headers=auth,
        files={"file": ("private.txt", b"private content", "text/plain")},
    )
    assert response.status_code == 200
    url = response.json()["url"]
    assert (await client.get(url, headers=_HEADERS)).content == b"private content"
    switched = {**_HEADERS, "Cookie": "id=bob-session"}
    assert (await client.get(url, headers=switched)).status_code == 404
    state["valid"] = False
    assert (await client.get(url, headers=_HEADERS)).status_code == 401


@pytest.mark.parametrize("switch_account", [False, True])
async def test_dsm_oauth_callback_checks_state_owner_and_preserves_base(
    dsm_env, monkeypatch, switch_account
):
    client, server, auth, _ = dsm_env
    user_id = (await client.get("/api/auth/me", headers=auth)).json()["id"]
    server.services.repos.connector_repo.create_oauth_state(
        state_id="test-state",
        state="synthetic-state",
        user_id=user_id,
        kind="notion",
        code_verifier="verifier",
        redirect_after="/connectors",
    )
    exchange = AsyncMock(return_value={"access_token": "synthetic-provider-token"})
    monkeypatch.setattr("octop.api.routers.connectors.exchange_oauth_code", exchange)
    headers = {**_HEADERS, "Sec-Fetch-Site": "cross-site"}
    headers.pop("Origin")
    if switch_account:
        headers["Cookie"] = "id=bob-session"
    denied = await client.get(
        "/octop/api/connectors/oauth/callback",
        params={"state": "synthetic-state", "code": "synthetic-code"},
    )
    assert denied.status_code == 404
    exchange.assert_not_awaited()
    response = await client.get(
        "/api/connectors/oauth/callback",
        headers=headers,
        params={"state": "synthetic-state", "code": "synthetic-code"},
    )
    if switch_account:
        assert response.status_code == 400
        exchange.assert_not_awaited()
    else:
        assert response.status_code == 200
        assert "/octop/connectors?oauth_state=test-state" in response.text
        assert exchange.await_args.kwargs["redirect_uri"] == (
            "http://testserver/octop/api/connectors/oauth/callback"
        )


async def test_dsm_internal_mcp_keeps_its_own_credential(dsm_env, monkeypatch):
    from octop.api.routers.internal_mcp import _service
    from octop.infra.connectors import qcc

    client, server, auth, _ = dsm_env
    created = await client.post(
        "/api/connector-instances",
        headers=auth,
        json={"kind": "qcc", "display_name": "Test", "credentials": {"api_key": "synthetic"}},
    )
    assert created.status_code == 201
    instance_id = created.json()["instance_id"]
    token = _service(server).decrypt(instance_id)["internal_token"]
    request = AsyncMock(return_value={"tools": []})
    monkeypatch.setattr(qcc, "request_resource", request)
    path = f"/api/internal/mcp/qcc/{instance_id}"
    body = {"id": 1, "method": "tools/list"}
    denied = await client.post(f"/octop{path}", params={"token": token}, json=body)
    assert denied.status_code == 404
    request.assert_not_awaited()
    assert (await client.post(path, params={"token": "wrong"}, json=body)).status_code == 401
    request.assert_not_awaited()
    assert (await client.post(path, params={"token": token}, json=body)).status_code == 200
    request.assert_awaited()
