# Plugin migration status

Maxwell migrated from a hardcoded tool list in `bot.py` to a plugin host.
The points below summarize the migration and remaining architectural work.

## Done

- `maxwell_core`: manifests, plugin lifecycle, tool registry, hooks, prompts,
  services, capabilities, provider/memory/transport protocols
- Built-in tools moved out of `bot.py` `_setup_tools` into `plugins/*`
- `bot_tools.py` and `tooling/helpers.py` keep the existing tool exports.
  Bundled plugins import their dependencies from individual `tooling` modules.
- Prompt components from plugin manifests; personality no longer injects age
  unless `BOT_BIRTHDAY` is set; "real person" identity wording removed
- Taint gate fails closed on a fresh user message (no `,confirm`)
- Plugin runtime (`spawn`/`after`/timeouts/health) is core, not extras
- Authenticated owner API enable/disable/reload/config
- Sample plugin under `examples/sample_plugin/`
- Autonomy routing, visible-output suppression, modern user-install send,
  `/diagnostics`, `/maintenance`, and `/maxwell` embed wrapping use host APIs instead of wrapping
  MaxwellBot methods
- Chat providers (primary / autonomy / aux) are constructed through
  `maxwell_core.providers.factory`
- Memory is published on the service container as `memory`
- Owner plugin install/uninstall from a local directory or zip, with
  rollback of a failed replace and preserved plugin data directories

## Updating local plugins

The checkout still starts with `python bot.py`. Imports from `bot`, `bot_tools`,
`tools`, `providers`, `config` and `plugin_manager` are available. If a plugin
imports a former top-level internal module directly, update the import before
restarting. File names in `DATA_DIR` and paths in `.env` stay the same.

| Previous import | Current import |
|---|---|
| `identity`, `control_defaults`, `conversation_memory`, `diagnostics_safety` | Add `maxwell.` before the module name |
| `premium_access`, `privacy`, `privacy_data`, `process_utils` | Add `maxwell.` before the module name |
| `provider_limits`, `runtime_lifecycle` | Add `maxwell.` before the module name |
| `channel_watch`, `context_hydration`, `inbox`, `media_payloads` | Add `maxwell.discord.` before the module name |
| `message_revisions`, `response_guard`, `typing_status`, `user_install` | Add `maxwell.discord.` before the module name |
| `knowledge_graph` | Add `maxwell.sites.` before the module name |
| `message_quota` | Add `maxwell.usage.` before the module name |
| `chess_game`, `generated_artifacts` | Add `tooling.` before the module name |
| `context_budget`, `request_phase` | Add `maxwell_core.` before the module name |
| `discord_account` | `maxwell.discord.account` |
| `discord_expressions` | `maxwell.discord.expressions` |
| `discord_media` | `maxwell.discord.media` |
| `discord_threads` | `maxwell.discord.threads` |
| `site_backend` | `maxwell.sites.backend` |
| `site_routes` | `maxwell.sites.routes` |
| `site_server` | `maxwell.sites.server` |
| `site_test` | `maxwell.sites.browser` |
| `site_validate` | `maxwell.sites.validate` |
| `web_page_text` | `maxwell.web.page_text` |
| `web_references` | `maxwell.web.references` |
| `web_search` | `maxwell.web.search` |
| `usage_commands` | `maxwell.usage.commands` |
| `usage_metrics` | `maxwell.usage.metrics` |
| `tool_progress` | `tooling.progress` |
| `tool_registry` | `tooling.reasoning` |
| `tool_schemas` | `tooling.schemas` |
| `bot_common` | `bot_parts.common` |

For example, use `from maxwell.sites import server as site_server` to keep
existing `site_server` calls. The tool names exposed to the model are unchanged.

## Remaining work

- Remote URL plugin install still requires a local path/zip the owner already
  trusts. Workbench covers generated local code. Manifests should set
  `requires_restart` when binary deps change.
- `maxwell/conversation_memory.py` is the live SQLite history service; plugins should
  take it from `ctx.service("memory")`. Legacy RAG/graph modules are offline only.

`bot.py` still has `_setup_tools`, but it loads the plugin host rather than
maintaining the old hardcoded list. Start from `plugins/*/plugin.json` and
`maxwell_core`.
