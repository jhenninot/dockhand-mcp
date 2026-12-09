"""Point d'entrée : ``python -m dockhand_mcp`` ou ``dockhand-mcp``."""

from __future__ import annotations

import logging
import re
import sys

import uvicorn

from .app import create_app
from .config import ConfigError, Settings


_SECRET_PATH = re.compile(r"(/mcp/)[^/?\s\"]+")


class RedactSecretPath(logging.Filter):
    """Masque le jeton passé dans l'URL (/mcp/<jeton>) dans les logs d'accès."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_SECRET_PATH.sub(r"\1***", a) if isinstance(a, str) else a for a in record.args)
        record.msg = _SECRET_PATH.sub(r"\1***", str(record.msg))
        return True


def main() -> None:
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"Erreur de configuration : {exc}", file=sys.stderr)
        sys.exit(2)
    logging.getLogger("uvicorn.access").addFilter(RedactSecretPath())
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, proxy_headers=True, forwarded_allow_ips="*")


if __name__ == "__main__":
    main()
