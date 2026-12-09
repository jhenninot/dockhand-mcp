import json

import httpx
import pytest
from mcp import Client
from starlette.testclient import TestClient

from dockhand_mcp.app import create_app
from dockhand_mcp.config import ConfigError, Settings
from dockhand_mcp.dockhand import DockhandClient, parse_sse
from dockhand_mcp.server import apply_env_changes, build_server, parse_env

TOKEN = "test-secret-token-0123456789"
COMPOSE = "services:\n  web:\n    image: nginx\n"
ENV = "# config\nPORT=8080\nDB_PASSWORD=hunter2\nAPI_TOKEN=\n"


class FakeDockhand:
    def __init__(self):
        self.compose = {"web": COMPOSE, "npm": COMPOSE}
        self.env = {"web": ENV}
        self.findings: list[dict] = []
        self.requests: list[tuple[str, str, dict, object]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path, params = request.url.path, dict(request.url.params)
        self.requests.append((request.method, path, params, body))
        match request.method, path:
            case "GET", "/api/environments":
                return httpx.Response(200, json=[{"id": 1, "name": "local", "connectionType": "socket"}])
            case "GET", "/api/stacks":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "name": "web",
                            "status": "running",
                            "containers": ["abc"],
                            "containerDetails": [
                                {"name": "web-1", "state": "running", "image": "nginx",
                                 "ports": [{"publicPort": 80, "privatePort": 8080}, {"publicPort": 80, "privatePort": 8080}]}
                            ],
                        },
                        {"name": "npm", "status": "running", "containers": []},
                    ],
                )
            case "GET", "/api/stack-stats":
                return httpx.Response(200, json=[{"name": "web", "cpuPercent": 1.234, "memoryUsage": 104857600}])
            case "GET", "/api/containers":
                return httpx.Response(
                    200, json=[{"id": "x", "name": "npm-app", "labels": {"com.docker.compose.project": "npm"}}]
                )
            case "POST", "/api/stacks/web/validate" | "/api/stacks/new/validate":
                return httpx.Response(200, json={"findings": self.findings, "counts": {}})
            case "GET", "/api/stacks/web/compose":
                return httpx.Response(200, json={"content": self.compose["web"], "composePath": "/s/web/compose.yaml"})
            case "PUT", "/api/stacks/web/compose":
                self.compose["web"] = body["content"]
                return httpx.Response(200, json={"success": True})
            case "GET", "/api/stacks/web/env/raw":
                return httpx.Response(200, json={"content": self.env["web"]})
            case "PUT", "/api/stacks/web/env/raw":
                self.env["web"] = body["content"]
                return httpx.Response(200, json={"success": True})
            case "POST", "/api/stacks/web/stop":
                return httpx.Response(200, json={"jobId": "j1"})
            case "GET", "/api/jobs/j1":
                return httpx.Response(200, json={"id": "j1", "status": "done", "lines": [], "result": {"success": True, "output": "stopped"}})
            case "POST", "/api/stacks/web/deploy":
                sse = 'event: progress\ndata: {"line": "pulling"}\n\nevent: result\ndata: {"success": true, "output": "up"}\n\n'
                return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
            case "POST", "/api/stacks":
                return httpx.Response(200, json={"success": True})
        return httpx.Response(404, json={"error": "not found"})


@pytest.fixture
def fake():
    return FakeDockhand()


@pytest.fixture
def settings(tmp_path):
    return Settings(
        dockhand_url="http://dockhand",
        dockhand_api_token="dh_x",
        mcp_auth_token=TOKEN,
        protected_stacks=frozenset({"npm"}),
        backup_dir=str(tmp_path / "backups"),
    )


@pytest.fixture
def dockhand(fake):
    client = DockhandClient("http://dockhand", "dh_x", transport=httpx.MockTransport(fake))
    client.poll_interval = 0
    return client


async def call(server, tool, args=None):
    async with Client(server) as client:
        return await client.call_tool(tool, args or {})


def data(result):
    assert not result.is_error, result.content
    sc = result.structured_content
    return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc


async def test_list_stacks_merges_stats(dockhand, settings):
    stacks = data(await call(build_server(dockhand, settings), "list_stacks"))
    web = next(s for s in stacks if s["name"] == "web")
    assert web["cpu_percent"] == 1.23 and web["memory_mb"] == 100.0
    assert web["containers"][0]["name"] == "web-1"
    assert web["containers"][0]["ports"] == ["80->8080"]


async def test_get_env_masks_secrets(dockhand, settings):
    out = data(await call(build_server(dockhand, settings), "get_env", {"name": "web"}))
    values = {v["key"]: v["value"] for v in out["variables"]}
    assert values == {"PORT": "8080", "DB_PASSWORD": "***", "API_TOKEN": ""}


async def test_set_env_vars_keeps_secrets_and_backs_up(fake, dockhand, settings, tmp_path):
    out = data(
        await call(build_server(dockhand, settings), "set_env_vars", {"name": "web", "set": {"PORT": "9090", "TZ": "Europe/Paris"}, "unset": ["API_TOKEN"]})
    )
    assert fake.env["web"] == "# config\nPORT=9090\nDB_PASSWORD=hunter2\nTZ=Europe/Paris\n"
    assert (tmp_path / "backups" / "web" / out["backup_id"]).read_text() == ENV


async def test_update_compose_validates_backs_up_and_deploys(fake, dockhand, settings):
    new = COMPOSE.replace("nginx", "nginx:1.27")
    out = data(await call(build_server(dockhand, settings), "update_compose", {"name": "web", "content": new}))
    assert out["applied"] and fake.compose["web"] == new
    put = next(b for m, p, _, b in fake.requests if m == "PUT")
    assert put["restart"] is True


async def test_update_compose_refuses_invalid(fake, dockhand, settings):
    fake.findings = [{"ruleId": "X", "severity": "error", "message": "boom"}]
    out = data(await call(build_server(dockhand, settings), "update_compose", {"name": "web", "content": "x"}))
    assert out["applied"] is False and fake.compose["web"] == COMPOSE


async def test_protected_stack_is_refused(dockhand, settings):
    result = await call(build_server(dockhand, settings), "stop_stack", {"name": "npm"})
    assert result.is_error


async def test_protected_container_restart_is_refused(dockhand, settings):
    result = await call(build_server(dockhand, settings), "restart_container", {"container": "npm-app"})
    assert result.is_error


async def test_stop_polls_job(dockhand, settings):
    out = data(await call(build_server(dockhand, settings), "stop_stack", {"name": "web"}))
    assert out["success"] and out["output"] == "stopped"


async def test_deploy_parses_sse(dockhand, settings):
    out = data(await call(build_server(dockhand, settings), "deploy_stack", {"name": "web", "pull": True}))
    assert out["success"] and out["output"] == "up"


async def test_restore_backup_round_trip(fake, dockhand, settings):
    server = build_server(dockhand, settings)
    first = data(await call(server, "update_compose", {"name": "web", "content": "services: {}\n", "deploy": False}))
    data(await call(server, "restore_backup", {"name": "web", "backup_id": first["backup_id"], "redeploy": False}))
    assert fake.compose["web"] == COMPOSE


async def test_read_only_hides_write_tools(dockhand, settings):
    from dataclasses import replace

    async with Client(build_server(dockhand, replace(settings, read_only=True))) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    assert "list_stacks" in names and "stop_stack" not in names and "update_compose" not in names


async def test_no_delete_tool(dockhand, settings):
    async with Client(build_server(dockhand, settings)) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    assert not any("delete" in n or "remove" in n or "prune" in n for n in names)


def test_parse_sse_and_env_helpers():
    assert parse_sse('event: result\ndata: {"success": true}\n\n') == [("result", {"success": True})]
    assert parse_env("export A=1\nSECRET_KEY=x\n")[1]["value"] == "***"
    content, changes = apply_env_changes("A=1\n", {"B": "a b"}, [])
    assert content == 'A=1\nB="a b"\n' and changes == ["ajoutée : B"]


def test_auth_middleware(settings, dockhand):
    client = TestClient(create_app(settings, dockhand))
    assert client.get("/health").status_code == 200
    assert client.post("/mcp", json={}).status_code == 401
    assert client.post("/mcp/wrong-token-xxxxxxxxxxxxxxxxx", json={}).status_code == 401


def test_config_requires_token(monkeypatch):
    monkeypatch.setenv("DOCKHAND_URL", "http://d")
    monkeypatch.setenv("DOCKHAND_API_TOKEN", "dh_x")
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    with pytest.raises(ConfigError):
        Settings.from_env()
    monkeypatch.setenv("MCP_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv("PROTECTED_STACKS", "a, b")
    assert Settings.from_env().protected_stacks == {"a", "b"}


def test_access_log_redacts_secret_path():
    import logging

    from dockhand_mcp.__main__ import RedactSecretPath

    record = logging.LogRecord("uvicorn.access", 20, "", 0, '%s - "%s %s HTTP/%s" %d', ("ip", "POST", f"/mcp/{TOKEN}", "1.1", 200), None)
    RedactSecretPath().filter(record)
    assert record.getMessage() == 'ip - "POST /mcp/*** HTTP/1.1" 200'
