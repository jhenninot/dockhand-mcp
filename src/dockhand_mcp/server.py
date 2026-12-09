"""Définition du serveur MCP et de ses outils."""

from __future__ import annotations

import datetime as dt
import os
import re
from pathlib import Path
from typing import Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from . import __version__
from .config import Settings
from .dockhand import DockhandClient, DockhandError

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

INSTRUCTIONS = """\
Pilotage des stacks Docker Compose du homelab via Dockhand.
- Une stack est désignée par son nom (voir list_stacks) ; un conteneur par son nom (voir get_stack).
- Pour diagnostiquer : get_stack (état des conteneurs), puis container_logs.
- Pour modifier une stack : lire d'abord get_compose, envoyer le fichier COMPLET à update_compose
  (le compose est validé, sauvegardé, puis redéployé si deploy=true). Les variables du .env se
  modifient une à une avec set_env_vars ; les valeurs secrètes ne sont jamais renvoyées en clair.
- Chaque modification crée une sauvegarde : list_backups / restore_backup pour revenir en arrière.
- Il n'existe volontairement aucun outil de suppression (stack, volume, données).
- Avant d'arrêter, de redéployer ou de modifier une stack, décrire le changement à l'utilisateur
  et obtenir son accord.
"""

SECRET_KEY = re.compile(r"(PASS|SECRET|TOKEN|KEY|AUTH|CREDENTIAL|PRIVATE|SALT|COOKIE|SESSION|DSN|API)", re.I)
ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*=(.*)$")
ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
STACK_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
MASK = "***"


# --- .env -------------------------------------------------------------------------------


def is_secret(key: str) -> bool:
    return bool(SECRET_KEY.search(key))


def parse_env(content: str) -> list[dict[str, Any]]:
    """Variables d'un .env, valeurs secrètes masquées."""
    out = []
    for line in content.splitlines():
        m = ENV_LINE.match(line)
        if not m:
            continue
        key, value = m.group(1), m.group(2).strip()
        secret = is_secret(key)
        out.append({"key": key, "value": (MASK if value else "") if secret else value, "secret": secret})
    return out


def _quote_env(value: str) -> str:
    if value == "" or re.fullmatch(r"[A-Za-z0-9_./:@,+=%-]*", value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$") + '"'


def apply_env_changes(content: str, set_vars: dict[str, str], unset: list[str]) -> tuple[str, list[str]]:
    """Modifie un .env ligne à ligne en conservant commentaires, ordre et valeurs non touchées."""
    changes: list[str] = []
    remaining = dict(set_vars)
    lines_out: list[str] = []
    for line in content.splitlines():
        m = ENV_LINE.match(line)
        key = m.group(1) if m else None
        if key in unset:
            changes.append(f"supprimée : {key}")
            continue
        if key in remaining:
            lines_out.append(f"{key}={_quote_env(remaining.pop(key))}")
            changes.append(f"modifiée : {key}")
            continue
        lines_out.append(line)
    for key, value in remaining.items():
        lines_out.append(f"{key}={_quote_env(value)}")
        changes.append(f"ajoutée : {key}")
    return "\n".join(lines_out) + "\n", changes


# --- Mise en forme -----------------------------------------------------------------------


def _mb(n: Any) -> float | None:
    return round(n / 1048576, 1) if isinstance(n, (int, float)) else None


def _stack_list(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, dict):
        for key in ("stacks", "items", "data"):
            if isinstance(data.get(key), list):
                return data[key]
        return []
    return data if isinstance(data, list) else []


def _container_summary(c: dict[str, Any]) -> dict[str, Any]:
    ports = c.get("ports")
    if isinstance(ports, list):
        ports = sorted(
            {
                f"{p.get('PublicPort') or p.get('publicPort')}->{p.get('PrivatePort') or p.get('privatePort')}"
                for p in ports
                if isinstance(p, dict) and (p.get("PublicPort") or p.get("publicPort"))
            }
        ) or None
    out = {
        "name": c.get("name") or c.get("Name") or c.get("service"),
        "service": c.get("service"),
        "image": c.get("image"),
        "state": c.get("state"),
        "status": c.get("status"),
        "health": c.get("health"),
        "ports": ports,
        "restart_count": c.get("restartCount") or None,
        "update_available": c.get("updateAvailable") or None,
    }
    return {k: v for k, v in out.items() if v not in (None, "", [])}


def _stack_summary(s: dict[str, Any], stats: dict[str, Any] | None) -> dict[str, Any]:
    containers = s.get("containerDetails") or s.get("containers") or []
    out: dict[str, Any] = {
        "name": s.get("name"),
        "status": s.get("status") or s.get("state"),
        "health": s.get("health"),
        "updates_available": s.get("updateCount") or None,
        "source": s.get("sourceType") or s.get("source") or s.get("type"),
        "containers": [_container_summary(c) for c in containers if isinstance(c, dict)],
    }
    if stats:
        out["cpu_percent"] = round(stats.get("cpuPercent", 0), 2)
        out["memory_mb"] = _mb(stats.get("memoryUsage"))
    return {k: v for k, v in out.items() if v not in (None, "", [])}


# --- Serveur ----------------------------------------------------------------------------


def build_server(dockhand: DockhandClient, settings: Settings) -> MCPServer:
    mcp = MCPServer(name="dockhand", title="Dockhand (stacks Docker)", instructions=INSTRUCTIONS, version=__version__)
    backup_root = Path(settings.backup_dir)
    env_cache: dict[str, int] = {}

    async def call(coro):
        try:
            return await coro
        except DockhandError as exc:
            raise ToolError(str(exc)) from exc

    async def env_id() -> int:
        if "id" in env_cache:
            return env_cache["id"]
        envs = await call(dockhand.environments())
        wanted = settings.dockhand_env
        if wanted:
            found = [e for e in envs if str(e.get("id")) == wanted or str(e.get("name", "")).casefold() == wanted.casefold()]
        else:
            found = envs if len(envs) == 1 else []
        if len(found) != 1:
            names = ", ".join(f"{e.get('name')} (id {e.get('id')})" for e in envs) or "aucun"
            raise ToolError(f"Environnement Dockhand ambigu ou introuvable ; définir DOCKHAND_ENV. Disponibles : {names}")
        env_cache["id"] = int(found[0]["id"])
        return env_cache["id"]

    def check_name(name: str) -> str:
        if not STACK_NAME.fullmatch(name or ""):
            raise ToolError(f"Nom de stack invalide : {name!r}")
        return name

    def guard(name: str) -> str:
        check_name(name)
        if name in settings.protected_stacks:
            raise ToolError(f"La stack {name!r} est protégée : le connecteur ne peut pas la modifier ni l'arrêter.")
        return name

    async def notify(title: str, message: str) -> None:
        if not settings.ntfy_url:
            return
        headers = {"Title": title.encode("utf-8"), "Tags": "whale"}
        if settings.ntfy_token:
            headers["Authorization"] = f"Bearer {settings.ntfy_token}"
        try:
            async with httpx.AsyncClient(timeout=5) as http:
                await http.post(settings.ntfy_url, content=message.encode("utf-8"), headers=headers)
        except httpx.HTTPError:
            pass

    def backup(name: str, kind: Literal["compose", "env"], content: str) -> str:
        folder = backup_root / name
        folder.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        path = folder / f"{stamp}.{kind}"
        n = 1
        while path.exists():
            n += 1
            path = folder / f"{stamp}-{n}.{kind}"
        path.write_text(content, encoding="utf-8")
        os.chmod(path, 0o600)
        return path.name

    async def containers_by_stack(env: int) -> dict[str, list[dict[str, Any]]]:
        result: dict[str, list[dict[str, Any]]] = {}
        for c in await call(dockhand.containers(env)):
            labels = c.get("labels") or {}
            project = c.get("stack") or c.get("composeProject") or labels.get("com.docker.compose.project")
            if project:
                result.setdefault(project, []).append(c)
        return result

    async def outcome(name: str, action: str, result: dict[str, Any]) -> dict[str, Any]:
        ok = result.get("success")
        await notify(f"Dockhand MCP : {action} {name}", "OK" if ok else f"ÉCHEC : {result.get('error') or ''}")
        return {"stack": name, "action": action, **result}

    # --- Lecture ------------------------------------------------------------------------

    @mcp.tool(annotations=READ_ONLY)
    async def list_stacks() -> list[dict[str, Any]]:
        """Liste les stacks Compose avec leur état, leurs conteneurs et leur consommation CPU/RAM."""
        env = await env_id()
        stacks = _stack_list(await call(dockhand.stacks(env)))
        try:
            stats = {s["name"]: s for s in await dockhand.stack_stats(env)}
        except DockhandError:
            stats = {}
        return [_stack_summary(s, stats.get(s.get("name"))) for s in stacks]

    @mcp.tool(annotations=READ_ONLY)
    async def get_stack(name: str) -> dict[str, Any]:
        """Détail d'une stack : état, conteneurs (état, santé, ports), consommation, chemins des fichiers."""
        env = await env_id()
        check_name(name)
        stacks = {s.get("name"): s for s in _stack_list(await call(dockhand.stacks(env)))}
        if name not in stacks:
            raise ToolError(f"Stack {name!r} introuvable. Stacks : {', '.join(sorted(map(str, stacks)))}")
        try:
            stats = next((s for s in await dockhand.stack_stats(env) if s.get("name") == name), None)
        except DockhandError:
            stats = None
        summary = _stack_summary(stacks[name], stats)
        if not summary.get("containers"):
            summary["containers"] = [_container_summary(c) for c in (await containers_by_stack(env)).get(name, [])]
        try:
            compose = await dockhand.get_compose(name, env)
            summary["compose_path"] = compose.get("composePath")
            summary["env_path"] = compose.get("envPath")
        except DockhandError:
            pass
        summary["protected"] = name in settings.protected_stacks
        return summary

    @mcp.tool(annotations=READ_ONLY)
    async def get_compose(name: str) -> dict[str, Any]:
        """Renvoie le contenu du fichier compose d'une stack (à relire avant toute modification)."""
        data = await call(dockhand.get_compose(check_name(name), await env_id()))
        return {"stack": name, "content": data.get("content", ""), "compose_path": data.get("composePath")}

    @mcp.tool(annotations=READ_ONLY)
    async def get_env(name: str) -> dict[str, Any]:
        """Liste les variables du .env d'une stack. Les valeurs secrètes (mots de passe, jetons…) sont masquées."""
        data = await call(dockhand.get_env_raw(check_name(name), await env_id()))
        if data.get("noEnvFile"):
            return {"stack": name, "variables": [], "note": "Pas de fichier .env pour cette stack."}
        return {"stack": name, "variables": parse_env(data.get("content", ""))}

    @mcp.tool(annotations=READ_ONLY)
    async def container_logs(container: str, tail: int = 100, since: str | None = None) -> dict[str, Any]:
        """Dernières lignes de logs d'un conteneur. `since` : durée Docker (ex. "30m", "2h") ou timestamp Unix."""
        tail = max(1, min(tail, 2000))
        logs = await call(dockhand.container_logs(container, await env_id(), tail, since))
        if len(logs) > 30000:
            logs = "…(tronqué)…\n" + logs[-30000:]
        return {"container": container, "logs": logs}

    @mcp.tool(annotations=READ_ONLY)
    async def validate_compose(name: str, content: str) -> dict[str, Any]:
        """Vérifie un fichier compose (syntaxe, ports en conflit, bonnes pratiques) sans rien appliquer."""
        env = await env_id()
        stacks = {s.get("name") for s in _stack_list(await call(dockhand.stacks(env)))}
        return await call(dockhand.validate(check_name(name), env, content, existing=name in stacks))

    @mcp.tool(annotations=READ_ONLY)
    async def deploy_history(name: str, limit: int = 10) -> list[dict[str, Any]]:
        """Derniers déploiements d'une stack (date, statut, erreur). Voir deploy_log pour le détail."""
        data = await call(dockhand.deploys(check_name(name), await env_id()))
        runs = data.get("runs", []) if isinstance(data, dict) else []
        keys = ("id", "triggeredBy", "triggeredAt", "duration", "status", "errorMessage")
        return [{k: r.get(k) for k in keys if r.get(k) is not None} for r in runs[: max(1, limit)]]

    @mcp.tool(annotations=READ_ONLY)
    async def deploy_log(name: str, run_id: int) -> dict[str, Any]:
        """Journal complet d'un déploiement (id issu de deploy_history)."""
        text = await call(dockhand.deploy_log(check_name(name), run_id))
        if len(text) > 30000:
            text = "…(tronqué)…\n" + text[-30000:]
        return {"stack": name, "run_id": run_id, "log": text}

    @mcp.tool(annotations=READ_ONLY)
    async def pending_updates() -> list[dict[str, Any]]:
        """Conteneurs pour lesquels une image plus récente est disponible (dernière vérification de Dockhand)."""
        data = await call(dockhand.pending_updates(await env_id()))
        return [
            {k: u.get(k) for k in ("containerName", "currentImage", "newerVersion", "checkedAt") if u.get(k)}
            for u in data.get("pendingUpdates", [])
            if u.get("hasImageUpdate")
        ]

    @mcp.tool(annotations=READ_ONLY)
    async def list_backups(name: str) -> list[dict[str, Any]]:
        """Sauvegardes des compose / .env d'une stack faites par ce connecteur avant chaque modification."""
        folder = backup_root / check_name(name)
        if not folder.is_dir():
            return []
        files = sorted(folder.iterdir(), reverse=True)
        return [{"backup_id": f.name, "kind": f.suffix.lstrip("."), "size": f.stat().st_size} for f in files]

    if settings.read_only:
        return mcp

    # --- Actions ------------------------------------------------------------------------

    @mcp.tool(annotations=WRITE)
    async def start_stack(name: str) -> dict[str, Any]:
        """Démarre une stack arrêtée."""
        return await outcome(name, "démarrage", await call(dockhand.start(guard(name), await env_id())))

    @mcp.tool(annotations=DESTRUCTIVE)
    async def stop_stack(name: str) -> dict[str, Any]:
        """Arrête une stack (les conteneurs sont stoppés, rien n'est supprimé)."""
        return await outcome(name, "arrêt", await call(dockhand.stop(guard(name), await env_id())))

    @mcp.tool(annotations=WRITE)
    async def restart_stack(name: str, mode: Literal["restart", "ordered", "recreate"] = "restart") -> dict[str, Any]:
        """Redémarre une stack. mode : restart (simple), ordered (stop puis start selon depends_on),
        recreate (recrée les conteneurs, utile après un changement d'image ou de .env)."""
        return await outcome(name, f"redémarrage ({mode})", await call(dockhand.restart(guard(name), await env_id(), mode)))

    @mcp.tool(annotations=WRITE)
    async def deploy_stack(
        name: str, pull: bool = False, build: bool = False, force_recreate: bool = False
    ) -> dict[str, Any]:
        """Déploie une stack (docker compose up -d). pull=true télécharge les nouvelles images (mise à jour),
        build=true reconstruit les images avec une section build, force_recreate recrée tous les conteneurs."""
        result = await call(
            dockhand.deploy(guard(name), await env_id(), pull=pull, build=build, forceRecreate=force_recreate)
        )
        return await outcome(name, "déploiement" + (" avec pull" if pull else ""), result)

    @mcp.tool(annotations=WRITE)
    async def restart_container(container: str) -> dict[str, Any]:
        """Redémarre un seul conteneur."""
        env = await env_id()
        for stack, cs in (await containers_by_stack(env)).items():
            if any(c.get("name") == container for c in cs):
                guard(stack)
        await call(dockhand.restart_container(container, env))
        await notify(f"Dockhand MCP : redémarrage {container}", "OK")
        return {"container": container, "restarted": True}

    # --- Modification -------------------------------------------------------------------

    @mcp.tool(annotations=DESTRUCTIVE)
    async def update_compose(name: str, content: str, deploy: bool = True, pull: bool = False) -> dict[str, Any]:
        """Remplace le fichier compose d'une stack par `content` (fichier COMPLET), puis redéploie si deploy=true.

        Le fichier est d'abord validé : s'il contient des erreurs, rien n'est appliqué.
        L'ancien fichier est sauvegardé (voir list_backups / restore_backup).
        """
        env = await env_id()
        guard(name)
        validation = await call(dockhand.validate(name, env, content, existing=True))
        errors = [f for f in validation.get("findings", []) if f.get("severity") == "error"]
        if errors:
            return {"stack": name, "applied": False, "errors": errors}
        current = await call(dockhand.get_compose(name, env))
        backup_id = backup(name, "compose", current.get("content", ""))
        result = await call(dockhand.put_compose(name, env, content, restart=deploy, pull=pull if deploy else None))
        out: dict[str, Any] = {
            "stack": name,
            "applied": True,
            "backup_id": backup_id,
            "warnings": [f.get("message") for f in validation.get("findings", []) if f.get("severity") == "warn"],
        }
        if isinstance(result, dict):
            out["result"] = {k: result[k] for k in ("success", "output", "error") if k in result}
        await notify(f"Dockhand MCP : compose modifié ({name})", f"Sauvegarde {backup_id}" + (", redéployé" if deploy else ""))
        return out

    @mcp.tool(annotations=DESTRUCTIVE)
    async def set_env_vars(
        name: str, set: dict[str, str] | None = None, unset: list[str] | None = None, redeploy: bool = False
    ) -> dict[str, Any]:
        """Ajoute, modifie (`set`) ou supprime (`unset`) des variables du .env d'une stack.

        Les autres lignes (commentaires, secrets) sont conservées telles quelles. L'ancien .env est
        sauvegardé. redeploy=true recrée ensuite les conteneurs pour appliquer les nouvelles valeurs.
        """
        set, unset = set or {}, unset or []
        if not set and not unset:
            raise ToolError("Rien à modifier : fournir `set` et/ou `unset`.")
        bad = [k for k in [*set, *unset] if not ENV_KEY.fullmatch(k)]
        if bad:
            raise ToolError(f"Noms de variables invalides : {bad}")
        if any("\n" in v for v in set.values()):
            raise ToolError("Les valeurs ne peuvent pas contenir de retour à la ligne.")
        env = await env_id()
        guard(name)
        current = (await call(dockhand.get_env_raw(name, env))).get("content", "")
        new_content, changes = apply_env_changes(current, set, unset)
        backup_id = backup(name, "env", current)
        await call(dockhand.put_env_raw(name, env, new_content))
        out: dict[str, Any] = {"stack": name, "changes": changes, "backup_id": backup_id}
        if redeploy:
            out["deploy"] = await call(dockhand.deploy(name, env, forceRecreate=False))
        await notify(f"Dockhand MCP : .env modifié ({name})", "\n".join(changes))
        return out

    @mcp.tool(annotations=DESTRUCTIVE)
    async def restore_backup(name: str, backup_id: str, redeploy: bool = True) -> dict[str, Any]:
        """Restaure une sauvegarde de compose ou de .env (voir list_backups). L'état actuel est
        lui-même sauvegardé avant restauration."""
        guard(name)
        path = backup_root / name / Path(backup_id).name
        if not path.is_file():
            raise ToolError(f"Sauvegarde {backup_id!r} introuvable pour {name!r}.")
        env = await env_id()
        content = path.read_text(encoding="utf-8")
        if path.suffix == ".compose":
            current = await call(dockhand.get_compose(name, env))
            saved = backup(name, "compose", current.get("content", ""))
            await call(dockhand.put_compose(name, env, content, restart=redeploy))
        elif path.suffix == ".env":
            current = await call(dockhand.get_env_raw(name, env))
            saved = backup(name, "env", current.get("content", ""))
            await call(dockhand.put_env_raw(name, env, content))
            if redeploy:
                await call(dockhand.deploy(name, env))
        else:
            raise ToolError("Type de sauvegarde inconnu.")
        await notify(f"Dockhand MCP : restauration ({name})", backup_id)
        return {"stack": name, "restored": backup_id, "previous_state_saved_as": saved, "redeployed": redeploy}

    @mcp.tool(annotations=WRITE)
    async def create_stack(name: str, compose: str, env: str | None = None, deploy: bool = False) -> dict[str, Any]:
        """Crée une nouvelle stack gérée par Dockhand (compose + .env optionnel), déployée si deploy=true.

        Le compose est validé avant création. Les données persistantes doivent aller dans
        /opt/appdata/<nom>/ (convention du homelab).
        """
        env_id_ = await env_id()
        guard(name)
        existing = {s.get("name") for s in _stack_list(await call(dockhand.stacks(env_id_)))}
        if name in existing:
            raise ToolError(f"La stack {name!r} existe déjà : utiliser update_compose.")
        validation = await call(dockhand.validate(name, env_id_, compose, existing=False))
        errors = [f for f in validation.get("findings", []) if f.get("severity") == "error"]
        if errors:
            return {"stack": name, "created": False, "errors": errors}
        body: dict[str, Any] = {"name": name, "compose": compose, "start": deploy}
        if env:
            body["rawEnvContent"] = env
        result = await call(dockhand.create_stack(env_id_, body))
        await notify(f"Dockhand MCP : stack créée ({name})", "déployée" if deploy else "non déployée")
        return {"stack": name, "created": True, "result": result}

    return mcp
