# dockhand-mcp

Connecteur MCP (Streamable HTTP) pour piloter ses stacks Docker Compose depuis Claude,
en passant par l'API de [Dockhand](https://dockhand.pro). Aucun accès au socket Docker :
toutes les opérations passent par Dockhand, qui reste la source de vérité (stacks suivies,
historique des déploiements, droits de l'utilisateur du jeton).

## Outils

| Lecture | Actions | Modification |
|---|---|---|
| `list_stacks`, `get_stack`, `get_compose`, `get_env` (secrets masqués), `container_logs`, `validate_compose`, `deploy_history`, `deploy_log`, `pending_updates`, `list_backups` | `start_stack`, `stop_stack`, `restart_stack`, `deploy_stack` (pull/build), `restart_container` | `update_compose`, `set_env_vars`, `create_stack`, `restore_backup` |

Garde-fous :
- aucun outil de suppression (stack, volume, image, données) ;
- `update_compose` valide le fichier avec Dockhand et refuse s'il y a des erreurs ;
- chaque modification sauvegarde l'ancien compose / .env dans `/data/backups/<stack>/`
  (restaurable avec `restore_backup`) ;
- `get_env` ne renvoie jamais les valeurs des variables secrètes (`*PASSWORD*`, `*TOKEN*`, `*KEY*`…) ;
  `set_env_vars` modifie le .env ligne à ligne sans toucher aux autres valeurs ;
- `PROTECTED_STACKS` : stacks qu'on ne peut ni arrêter, ni redéployer, ni modifier ;
- `READ_ONLY=true` : seuls les outils de lecture sont exposés ;
- notifications ntfy optionnelles pour chaque action.

## Installation

1. Dans Dockhand, créer un jeton API (`dh_...`).
2. Copier `.env.example` en `.env` et le remplir ; `docker compose up -d`
   (ou créer la stack dans Dockhand avec `docker-compose.yml`).
3. Exposer le port en HTTPS via le reverse proxy.
4. Dans claude.ai : Paramètres > Connecteurs > Ajouter un connecteur personnalisé,
   URL `https://<domaine>/mcp/<MCP_AUTH_TOKEN>`.
   Pour Claude Code : `claude mcp add --transport http dockhand https://<domaine>/mcp --header "Authorization: Bearer <MCP_AUTH_TOKEN>"`.

## Développement

```bash
pip install -e ".[dev]"
pytest -q
```
