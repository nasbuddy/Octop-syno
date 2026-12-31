"""Real DSM + Harness routing with all outbound model and quota HTTP calls intercepted."""

from __future__ import annotations

import asyncio
import json
import re

import httpx
import pytest

from octop.infra.agents.providers import official
from octop.infra.auth import dsm
from tests.integration.test_auth_dsm import _HEADERS
from tests.support.app import octop_client
from tests.support.http import chat_ws_path, ws_connect


@pytest.fixture
def gateway(monkeypatch):
    calls = []

    async def respond(self, request):
        await request.aread()
        calls.append(request)
        if request.url.path == "/api/ai/quota":
            return httpx.Response(
                200,
                json={
                    "enabled": True,
                    "remaining": 500000,
                    "rewardTokens": 100000,
                    "rewardsToday": 0,
                    "dailyLimit": 10,
                    "rewardPlatforms": ["android"],
                    "extra": "do not forward",
                },
            )
        if request.url.path == "/api/ai/reward":
            return httpx.Response(200, json={"ticket": "a" * 32, "extra": "do not forward"})
        if request.url.path == "/api/ai/reward/status":
            return httpx.Response(200, json={"credited": True, "extra": "do not forward"})
        if request.url.path in ("/api/ai/v1/chat/completions", "/v1/chat/completions"):
            payload = json.loads(request.content)
            chunk = {
                "id": "chatcmpl-test",
                "model": "chat",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "delta": {"role": "assistant", "content": "test-response"},
                        "index": 0,
                        "finish_reason": "stop",
                    }
                ],
            }
            if request.url.host == "nas.my-nas.site" and not any(
                m["role"] == "tool" for m in payload["messages"]
            ):
                chunk["choices"][0].update(
                    finish_reason="tool_calls",
                    delta={
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "question_1",
                                "type": "function",
                                "function": {
                                    "name": "ask_user_question",
                                    "arguments": json.dumps(
                                        {"questions": [{"question": "Proceed?"}]}
                                    ),
                                },
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
            )
        return httpx.Response(404)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    return calls


@pytest.fixture
async def nas(tmp_octop_home, monkeypatch, gateway):
    monkeypatch.setenv("OCTOP_DSM_AUTH", "1")
    monkeypatch.setattr(
        dsm,
        "verify_session",
        lambda context: (
            dsm.DsmIdentity("bob", 1027, False)
            if context.session_id() == "bob-session"
            else dsm.DsmIdentity("alice", 1026, True)
        ),
    )
    async with octop_client(tmp_octop_home, patch_llm=False, bind_database=False) as (
        client,
        server,
    ):
        login = await client.get("/api/auth/dsm/session", headers=_HEADERS)
        assert login.status_code == 200
        auth = {**_HEADERS, "Authorization": f"Bearer {login.json()['access_token']}"}
        yield client, server, auth


async def test_balance_and_reward_are_shared_but_credentials_are_not_exposed(nas, gateway):
    client, server, auth = nas
    prefix = "/api/providers/official"
    assert (await client.get(prefix + "/quota")).status_code == 401
    bob = {**_HEADERS, "Cookie": "id=bob-session"}
    login = await client.get("/api/auth/dsm/session", headers=bob)
    bob["Authorization"] = f"Bearer {login.json()['access_token']}"
    responses = await asyncio.gather(
        *(client.get(prefix + "/quota", headers=headers) for headers in [auth, bob])
    )
    assert all(r.status_code == 200 for r in responses)
    assert (
        responses[0].json()
        == responses[1].json()
        == {
            "enabled": True,
            "remaining": 500000,
            "rewardTokens": 100000,
            "rewardsToday": 0,
            "dailyLimit": 10,
            "rewardPlatforms": ["android"],
        }
    )
    valid = {"platform": "android", "codeId": "123"}
    grant = await client.post(prefix + "/reward", headers=bob, json={**valid, "amount": 10000000})
    assert grant.json() == {"ticket": "a" * 32}
    status = await client.post(prefix + "/reward/status", headers=bob, json=grant.json())
    assert status.json() == {"credited": True}
    invalid = await client.post(prefix + "/reward", headers=bob, json={**valid, "codeId": "x"})
    assert invalid.status_code == 422
    calls = [r for r in gateway if r.url.host == "nas.my-nas.site"]
    assert [r.method for r in calls] == ["GET", "GET", "POST", "POST"]
    assert json.loads(calls[-2].content) == valid
    assert json.loads(calls[-1].content) == grant.json()
    assert all("cookie" not in r.headers and "x-syno-token" not in r.headers for r in calls)
    key = calls[0].headers["authorization"]
    assert all(r.headers["authorization"] == key for r in calls)
    assert key != auth["Authorization"] and re.fullmatch("Bearer nas_[0-9a-f]{64}", key)
    assert (await client.get("/api/providers", headers=bob)).json() == []
    assert (await client.get("/api/admin/providers", headers=auth)).json() == []
    assert server.services.secret_repo.get("nas_official_gateway").hex() == key.split("_")[1]


async def test_no_cloud_in_non_dsm_deployment(env):
    client, _, auth = env
    assert (await client.get("/api/providers/official/quota", headers=auth)).status_code == 404


async def test_official_chat_requires_explicit_turn_without_any_private_model(nas, gateway):
    client, server, auth = nas
    agents = (await client.get("/api/agents", headers=auth)).json()
    assert len(agents) == 1
    aid = agents[0]["agent_id"]
    registry = server.app_runtime.agent_registry
    for _ in range(100):
        row = registry.get_row(aid)
        if row.last_state in ("running", "failed"):
            break
        await asyncio.sleep(0.05)
    assert row.last_state == "running", row.last_error
    assert registry.resolve_fallback_model_ref() is None
    assert (await client.get("/api/providers/resolved", headers=auth)).json() == []
    created = await client.post(f"/api/agents/{aid}/threads", headers=auth)
    tid = created.json()["thread_id"]

    async def authenticated_ws(scope, receive, send):
        scope["headers"] += [(k.lower().encode(), v.encode()) for k, v in _HEADERS.items()]
        await client._octop_app(scope, receive, send)

    async with ws_connect(authenticated_ws, chat_ws_path(aid, auth)) as ws:
        await ws.send_json(
            {
                "type": "user_turn",
                "thread_id": tid,
                "mcp_servers": [],
                "text": "synthetic request",
                "default_model": official.MODEL_REF,
            }
        )
        frames = await ws.drain_turn()
        assert not [frame for frame in frames if frame.get("type") == "error"], frames
        assert "hitl_required" in str(frames)
    resume = await client.post(
        f"/api/agents/{aid}/chat/hitl/resume",
        headers=auth,
        json={"thread_id": tid, "decisions": [{"type": "respond", "message": "confirmed"}]},
    )
    assert resume.status_code == 200 and "test-response" in resume.text
    calls = [r for r in gateway if r.url.host == "nas.my-nas.site"]
    assert len(calls) == 2
    assert calls[0].headers["Authorization"] == calls[1].headers["Authorization"]
    assert "confirmed" in str(json.loads(calls[1].content)["messages"])
    assert str(calls[0].url) == official.GATEWAY + "/v1/chat/completions"
    body = json.loads(calls[0].content)
    assert body["model"] == "chat" and body["stream"] and body["tools"]
    assert body["stream_options"]["include_usage"] is True
    assert re.fullmatch("Bearer nas_[0-9a-f]{64}", calls[0].headers["Authorization"])
    assert calls[0].headers["Authorization"][7:] not in str(frames)
    assert server.app_runtime.gateway.thread_registry.get_thread(tid).model_ref is None

    # Installing a private provider does not enroll it in the official gateway.
    created = await client.post(
        "/api/admin/providers",
        headers=auth,
        json={
            "name": "private",
            "kind": "openai",
            "base_url": "https://private.example/v1",
            "api_key": "private-test-key",
            "models": [{"id": "local-model"}],
        },
    )
    assert created.status_code == 201
    assert registry.resolve_fallback_model_ref() == "private/local-model"
    async with ws_connect(authenticated_ws, chat_ws_path(aid, auth)) as ws:
        await ws.send_json(
            {"type": "user_turn", "thread_id": tid, "mcp_servers": [], "text": "private follow-up"}
        )
        private_frames = await ws.drain_turn()
        assert "test-response" in str(private_frames)
    assert len([r for r in gateway if r.url.host == "nas.my-nas.site"]) == 2
    private = [r for r in gateway if r.url.host == "private.example"]
    assert private and all(r.headers["Authorization"] == "Bearer private-test-key" for r in private)
