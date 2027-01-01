# Configuration reference

Every setting is read from an environment variable (and, where shown, a CLI flag).
Values come from [`lava_mcp/config.py`](../lava_mcp/config.py), which is authoritative.
See [`.env.example`](../.env.example) for a commented starting point.

## Connection & core

| Env var | CLI flag | Default | Meaning |
|---|---|---|---|
| `LAVA_URL` | `--url` | (empty) | LAVA base URL. Pins the server to one instance; empty = multi-tenant (clients send `X-Lava-Url`). stdio fallback. |
| `LAVA_TOKEN` | `--token` | (none) | API token, for stdio only. In HTTP mode each client sends its own `X-Lava-Token`, and the server refuses to start with this set. |
| `LAVA_IDENTITY` | `--identity`, `-i` | (none) | A lavacli identity from `$XDG_CONFIG_HOME/lavacli.yaml` (default `~/.config/lavacli.yaml`) supplying the URL and token. With no URL set, stdio tries `default`. An explicit `--url`/`--token` wins, and the identity's token is only used for its own instance. In HTTP mode only the URL is taken. |
| `LAVA_API_VERSION` | `--api-version` | `v0.2` | REST version. The queue, running and lab-health tools use v0.2 `devicetypes/summary/` where the instance has it, and otherwise build the same figures from job and device listings. |
| `LAVA_MCP_READ_ONLY` | `--read-only` | `false` | Offer only the tools that read: no job writes, admin tools, board session or console tools, or artifact create/delete. |
| `LAVA_MCP_ADMIN_TOOLS` | `--admin-tools` | `false` | Offer the admin write tools (`get_admin_file`, `set_admin_file`, `set_device_health`, `set_worker_health`). Never offered with `--read-only`. LAVA still checks the caller's own permissions. |
| `LAVA_MCP_TIMEOUT` | — | `30` | LAVA HTTP client timeout (seconds). |
| `LAVA_MCP_LOG_LEVEL` | — | `INFO` | Log level for the server's own log on stderr (`DEBUG`, `INFO`, `WARNING`, ...). |

## Serving (hosted mode)

| Env var | CLI flag | Default | Meaning |
|---|---|---|---|
| `LAVA_MCP_TRANSPORT` | `--transport` | `stdio` | `stdio` or `streamable-http`. |
| `LAVA_MCP_HOST` / `LAVA_MCP_PORT` | `--host` / `--port` | `127.0.0.1` / `8000` | HTTP bind. |
| `LAVA_MCP_JSON_RESPONSE` | — | `true` | Plain-JSON HTTP responses (proxy/client friendly). |
| `LAVA_MCP_STATELESS` | — | `false` | Keep sessions stateful so the gateway lifespan starts once. |

## Interactive SSH gateway

Powers [board sessions](board-sessions.md) and the [serial console](serial-console.md).

| Env var | CLI flag | Default | Meaning |
|---|---|---|---|
| `LAVA_MCP_GATEWAY_ENABLED` | `--gateway` | `false` | Enable the interactive SSH gateway. |
| `LAVA_MCP_GATEWAY_PORT` | `--gateway-port` | `2222` | Internal loopback asyncssh port the WS bridge relays to. |
| `LAVA_MCP_GATEWAY_ADVERTISE_HOST` | `--gateway-advertise-host` | (host) | Host label containers dial back to. |
| `LAVA_MCP_GATEWAY_ADVERTISE_PORT` | — | (none) | Advertised port, if different. |
| `LAVA_MCP_GATEWAY_WS_URL` | `--gateway-ws-url` | (empty) | Advertised `wss://host/mcp/gateway-ssh` URL (served on the MCP app, same port as `/mcp`). **Required** for interactive sessions; clients use the `lava-ws-proxy` ProxyCommand (python3 + the `websockets` package), fetched from the MCP. |
| `LAVA_MCP_GATEWAY_HUMAN_KEY_TTL` | — | `3600` | Lifetime (seconds) of an ephemeral human key from `attach_*`. |
| `LAVA_MCP_SESSION_DIR` | — | (empty) | Directory where live sessions and the gateway host key are saved, so sessions survive a server restart. Put it on a volume. Empty = in memory only (a restart drops every session). |

## Access control (all default to open)

The general LAVA-proxy tools are **never** gated — they equal using your own LAVA token.
These gate only the interactive features.

| Env var | CLI flag | Meaning |
|---|---|---|
| `LAVA_MCP_GATEWAY_ALLOW_IPS` | `--gateway-allow-ip` | Source IPs/CIDRs allowed to reach the gateway (checked at the WS bridge against Caddy's forwarded client IP; empty = all). |
| `LAVA_MCP_HTTP_ALLOW_USERS` | `--http-allow-user` | LAVA users allowed the interactive *use* tools (open/run/close/list session, open console, support check). |
| `LAVA_MCP_SSH_ALLOW_USERS` | `--ssh-allow-user` | LAVA users allowed the *attach* tools that hand out SSH/console keys. |
| `LAVA_MCP_REMOTE_ACCESS_TAG` | `--remote-access-tag` | Device tag a device must carry to host remote-access sessions (default `allow-remote-access`; empty = no per-device gate). |

## Interactive session assets

Where lab workers pull the container image and fetch the test definition. Override only
if you host them elsewhere.

| Env var | Default | Meaning |
|---|---|---|
| `LAVA_MCP_INTERACTIVE_IMAGE` | `interactive:<server build>` | Board-session container image. Defaults to the interactive image of the **running server's build**: `sha-<commit>` for a master image, the version for a release (`:latest` only if neither is known, e.g. an uninstalled dev checkout). |
| `LAVA_MCP_INTERACTIVE_REPO` | `https://github.com/lava-mcp/lava-mcp.git` | Git repo the test definition / proxy compose are fetched from. |
| `LAVA_MCP_INTERACTIVE_PATH` | `interactive/ssh-gateway.yaml` | Board test-definition path in that repo. |
| `LAVA_MCP_INTERACTIVE_REF` | (server build) | Git revision (tag/branch/SHA) the fetched test definition and ser2net-proxy compose are pinned to. **Defaults to the running server's build** (its commit for a master image, its version for a release), so a deployed container pins its in-job assets to itself with no config. Set empty to leave assets unpinned (repo default branch, `:latest` images). |
| `LAVA_MCP_INTERACTIVE_TAG` | (server build) | Tag of the interactive and ser2net-proxy images (the latter injected as `SER2NET_PROXY_TAG`). Defaults to `sha-<commit>` for a master image, else the version, else `LAVA_MCP_INTERACTIVE_REF` when that is set. |
| `LAVA_MCP_BUILD_COMMIT` | (set in the image) | The commit a master server image was built from; CI bakes it in. Overriding it is only useful for testing. |

## Artifact store

See [artifact-store.md](artifact-store.md).

| Env var | Default | Meaning |
|---|---|---|
| `LAVA_MCP_ARTIFACTS_ENABLED` | `0` | Enable the temporary artifact store. |
| `LAVA_MCP_ARTIFACT_DIR` | (temp subdir) | On-disk store location (stable default survives restart). |
| `LAVA_MCP_ARTIFACT_BASE_URL` | (from gateway WS URL) | External base URL for `get_url` (derived unless set). |
| `LAVA_MCP_ARTIFACT_TTL_DEFAULT` | `21600` (6h) | Default artifact TTL (seconds). |
| `LAVA_MCP_ARTIFACT_TTL_MAX` | `604800` (7 days) | Maximum artifact TTL, also the cap for `extend_artifact`. |
| `LAVA_MCP_ARTIFACT_MAX_BYTES` | `6442450944` (6 GB) | Per-artifact size cap. |
| `LAVA_MCP_ARTIFACT_MIN_FREE_FRACTION` | `0.10` | Reject uploads that would cross this free-disk line. |
| `LAVA_MCP_ARTIFACT_USER_QUOTA_BYTES` | `68719476736` (64 GiB) | Total size one user's live artifacts may hold; `0` disables. |

## LAVA docs & source mirror

See [lava-source-docs.md](lava-source-docs.md).

| Env var | Default | Meaning |
|---|---|---|
| `LAVA_SOURCE_REPO` | (empty) | Git repo the deployed LAVA was built from. Enables `read_lava_docs`. |
| `LAVA_DOCS_FALLBACK` | `https://gitlab.com/lava/lava` | With no `LAVA_SOURCE_REPO`, `read_lava_docs` fetches files from this GitLab project at the instance's commit, else its release, else `master`, and says which. Empty disables. |
| `LAVA_SOURCE_REF` | (derived) | Ref to check out; empty = derive from the LAVA API version. |
| `LAVA_SOURCE_DIR` | (temp subdir) | Local checkout dir for the mirror. |
| `LAVA_SOURCE_POLL_INTERVAL` | `300` | Seconds between version re-reads / checkout updates. |

## Bug-report inbox

See [bug-reports.md](bug-reports.md).

| Env var | Default | Meaning |
|---|---|---|
| `LAVA_MCP_BUG_REPORTS_ENABLED` | `1` | Offer the bug-report tools (`report_bug`, `my_bug_reports`, `list_bug_reports`, `respond_bug_report`, `resolve_bug_report`, `purge_bug_report`). |
| `LAVA_MCP_BUG_REPORT_DIR` | (temp subdir) | Where reports are stored (one small JSON each; resolved ones under `archive/`). |
| `LAVA_MCP_BUG_REPORT_MAX_BYTES` | `8192` | Per-report text cap (summary + details + category). |
| `LAVA_MCP_BUG_REPORT_TOTAL_MAX_BYTES` | `4194304` (4 MB) | Whole-inbox disk cap (open + archived). |
| `LAVA_MCP_BUG_REPORT_MAX_COUNT` | `1000` | Max open reports; also bounds the archive (oldest resolved aged out past it). |
| `LAVA_MCP_BUG_ADMIN_USERS` | (empty) | Reviewing the inbox (`list`/`respond`/`resolve`/`purge`) requires a LAVA **admin (superuser)** account, detected via the REST API. This list narrows further if set (reviewer must be a LAVA admin **and** named); empty = any LAVA admin. Filing and reading your own are always open. |
