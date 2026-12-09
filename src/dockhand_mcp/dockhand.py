"""Client minimal de l'API REST Dockhand."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from urllib.parse import quote

import httpx


class DockhandError(RuntimeError):
    pass


RUNNING_JOB_STATES = {"pending", "queued", "running", "started", "in_progress"}


def parse_sse(text: str) -> list[tuple[str, Any]]:
    """Découpe un flux Server-Sent Events en (event, data), data décodé en JSON si possible."""
    events: list[tuple[str, Any]] = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        name, data_lines = "message", []
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if not data_lines:
            continue
        raw = "\n".join(data_lines)
        try:
            data: Any = json.loads(raw)
        except ValueError:
            data = raw
        events.append((name, data))
    return events


def _line_text(data: Any) -> str | None:
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        for key in ("line", "message", "output", "text", "log"):
            if isinstance(data.get(key), str):
                return data[key]
    return None


def normalize_result(result: Any, lines: list[str] | None = None) -> dict[str, Any]:
    """Ramène les différentes formes de résultat de job à {success, output, error}."""
    out: dict[str, Any] = {"success": False, "output": "", "error": None}
    if isinstance(result, dict):
        out["success"] = bool(result.get("success", not result.get("error")))
        output = result.get("output")
        if isinstance(output, list):
            output = "\n".join(str(o) for o in output)
        out["output"] = output or ""
        out["error"] = result.get("error") or result.get("message") if not out["success"] else None
    elif isinstance(result, bool):
        out["success"] = result
    if not out["output"] and lines:
        out["output"] = "\n".join(lines)
    if isinstance(out["output"], str) and len(out["output"]) > 8000:
        out["output"] = "…(tronqué)…\n" + out["output"][-8000:]
    return out


class DockhandClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 30.0,
        job_timeout: float = 600.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.job_timeout = job_timeout
        self.poll_interval = 1.0
        self._http = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=timeout,
            transport=transport,
        )

    # --- Bas niveau ------------------------------------------------------------------

    async def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise DockhandError(f"Dockhand injoignable ({method} {path}) : {exc}") from exc
        if resp.status_code >= 400:
            try:
                body = resp.json()
                detail = body.get("error") or body.get("message") or body
            except ValueError:
                detail = resp.text[:500]
            raise DockhandError(f"Dockhand {method} {path} -> HTTP {resp.status_code} : {detail}")
        return resp

    async def get(self, path: str, **params: Any) -> Any:
        params = {k: v for k, v in params.items() if v is not None}
        return (await self.request("GET", path, params=params)).json()

    async def send(self, method: str, path: str, body: Any = None, **params: Any) -> Any:
        params = {k: v for k, v in params.items() if v is not None}
        resp = await self.request(method, path, params=params, json=body)
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            return resp.text

    async def run_job(self, path: str, body: Any = None, **params: Any) -> dict[str, Any]:
        """Lance une action longue (deploy, restart…) et attend son résultat final.

        Dockhand répond, selon la route, soit directement {success, output}, soit un
        {jobId} à interroger, soit un flux SSE terminé par un événement « result ».
        """
        params = {k: v for k, v in params.items() if v is not None}
        resp = await self.request(
            "POST", path, params=params, json=body if body is not None else {}, timeout=self.job_timeout
        )
        if "text/event-stream" in resp.headers.get("content-type", ""):
            return self._result_from_events(parse_sse(resp.text))
        data = resp.json() if resp.content else {}
        if isinstance(data, dict) and data.get("jobId") and "success" not in data:
            return await self.wait_job(data["jobId"])
        return normalize_result(data)

    def _result_from_events(self, events: list[tuple[str, Any]]) -> dict[str, Any]:
        lines = [t for _, d in events if (t := _line_text(d))]
        for name, data in reversed(events):
            if name in ("result", "done", "complete") or (isinstance(data, dict) and "success" in data):
                return normalize_result(data, lines)
            if name == "error":
                return normalize_result({"success": False, "error": _line_text(data) or str(data)}, lines)
        return normalize_result({"success": False, "error": "Pas de résultat final dans le flux Dockhand."}, lines)

    async def wait_job(self, job_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + self.job_timeout
        while True:
            job = await self.get(f"/api/jobs/{quote(job_id)}")
            status = str(job.get("status", "")).lower()
            if status not in RUNNING_JOB_STATES:
                lines = [t for ln in job.get("lines") or [] if (t := _line_text(ln.get("data")))]
                result = job.get("result")
                if result is None:
                    result = {"success": status in {"done", "completed", "success", "succeeded"}}
                return normalize_result(result, lines)
            if time.monotonic() > deadline:
                return {"success": False, "output": "", "error": f"Job {job_id} toujours en cours (statut {status})."}
            await asyncio.sleep(self.poll_interval)

    # --- Environnements ----------------------------------------------------------------

    async def environments(self) -> list[dict[str, Any]]:
        return await self.get("/api/environments")

    # --- Stacks ------------------------------------------------------------------------

    @staticmethod
    def _stack(name: str, suffix: str = "") -> str:
        return f"/api/stacks/{quote(name, safe='')}{suffix}"

    async def stacks(self, env: int) -> Any:
        return await self.get("/api/stacks", env=env)

    async def stack_stats(self, env: int) -> list[dict[str, Any]]:
        return await self.get("/api/stack-stats", env=env)

    async def get_compose(self, name: str, env: int) -> dict[str, Any]:
        return await self.get(self._stack(name, "/compose"), env=env)

    async def put_compose(self, name: str, env: int, content: str, **options: Any) -> Any:
        body = {"content": content, **{k: v for k, v in options.items() if v is not None}}
        return await self.send("PUT", self._stack(name, "/compose"), body, env=env)

    async def get_env_raw(self, name: str, env: int) -> dict[str, Any]:
        return await self.get(self._stack(name, "/env/raw"), env=env)

    async def put_env_raw(self, name: str, env: int, content: str) -> Any:
        return await self.send("PUT", self._stack(name, "/env/raw"), {"content": content}, env=env)

    async def validate(self, name: str, env: int, compose: str, existing: bool) -> dict[str, Any]:
        return await self.send("POST", self._stack(name, "/validate"), {"compose": compose, "existing": existing}, env=env)

    async def create_stack(self, env: int, body: dict[str, Any]) -> Any:
        return await self.send("POST", "/api/stacks", body, env=env)

    async def deploy(self, name: str, env: int, **options: Any) -> dict[str, Any]:
        return await self.run_job(self._stack(name, "/deploy"), {k: v for k, v in options.items() if v is not None}, env=env)

    async def restart(self, name: str, env: int, mode: str) -> dict[str, Any]:
        return await self.run_job(self._stack(name, "/restart"), env=env, mode=mode)

    async def start(self, name: str, env: int) -> dict[str, Any]:
        return await self.run_job(self._stack(name, "/start"), env=env)

    async def stop(self, name: str, env: int) -> dict[str, Any]:
        return await self.run_job(self._stack(name, "/stop"), env=env)

    async def deploys(self, name: str, env: int) -> dict[str, Any]:
        return await self.get(self._stack(name, "/deploys"), env=env)

    async def deploy_log(self, name: str, run_id: int) -> str:
        return (await self.request("GET", self._stack(name, f"/deploys/{int(run_id)}/log"))).text

    # --- Conteneurs --------------------------------------------------------------------

    async def containers(self, env: int) -> list[dict[str, Any]]:
        return await self.get("/api/containers", env=env, all="true")

    async def container_logs(self, container: str, env: int, tail: int, since: str | None) -> str:
        data = await self.get(f"/api/containers/{quote(container, safe='')}/logs", env=env, tail=tail, since=since)
        return data.get("logs", "") if isinstance(data, dict) else str(data)

    async def restart_container(self, container: str, env: int) -> Any:
        return await self.send("POST", f"/api/containers/{quote(container, safe='')}/restart", env=env)

    async def pending_updates(self, env: int) -> dict[str, Any]:
        return await self.get("/api/containers/pending-updates", env=env)
