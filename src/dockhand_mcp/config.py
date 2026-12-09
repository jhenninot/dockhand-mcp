"""Configuration lue depuis les variables d'environnement."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


class ConfigError(RuntimeError):
    pass


def _bool(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _list(value: str | None) -> frozenset[str]:
    return frozenset(v.strip() for v in (value or "").split(",") if v.strip())


@dataclass(frozen=True)
class Settings:
    dockhand_url: str
    dockhand_api_token: str
    mcp_auth_token: str | None
    # Id ou nom de l'environnement Dockhand ; vide = le seul environnement existant.
    dockhand_env: str | None = None
    # Mode lecture seule : les outils d'action et de modification ne sont pas exposés.
    read_only: bool = False
    # Stacks qu'on ne peut ni arrêter, ni redéployer, ni modifier via le connecteur.
    protected_stacks: frozenset[str] = field(default_factory=frozenset)
    # Sauvegardes des compose / .env avant chaque modification.
    backup_dir: str = "/data/backups"
    # Notifications ntfy des actions (optionnel).
    ntfy_url: str | None = None
    ntfy_token: str | None = None
    host: str = "0.0.0.0"
    port: int = 8000
    timeout: float = 30.0
    # Durée maximale d'attente d'un déploiement / redémarrage.
    job_timeout: float = 600.0

    @classmethod
    def from_env(cls) -> Settings:
        url = os.environ.get("DOCKHAND_URL", "").rstrip("/")
        token = os.environ.get("DOCKHAND_API_TOKEN", "")
        if not url or not token:
            raise ConfigError("DOCKHAND_URL et DOCKHAND_API_TOKEN sont obligatoires.")

        auth = os.environ.get("MCP_AUTH_TOKEN") or None
        if auth is None and not _bool(os.environ.get("MCP_ALLOW_NO_AUTH")):
            raise ConfigError(
                "MCP_AUTH_TOKEN est obligatoire (ou MCP_ALLOW_NO_AUTH=true pour un usage purement local)."
            )
        if auth is not None and len(auth) < 24:
            raise ConfigError("MCP_AUTH_TOKEN doit faire au moins 24 caractères.")

        return cls(
            dockhand_url=url,
            dockhand_api_token=token,
            mcp_auth_token=auth,
            dockhand_env=os.environ.get("DOCKHAND_ENV") or None,
            read_only=_bool(os.environ.get("READ_ONLY")),
            protected_stacks=_list(os.environ.get("PROTECTED_STACKS")),
            backup_dir=os.environ.get("BACKUP_DIR", "/data/backups"),
            ntfy_url=os.environ.get("NTFY_URL") or None,
            ntfy_token=os.environ.get("NTFY_TOKEN") or None,
            host=os.environ.get("HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "8000")),
            timeout=float(os.environ.get("DOCKHAND_TIMEOUT", "30")),
            job_timeout=float(os.environ.get("JOB_TIMEOUT", "600")),
        )
