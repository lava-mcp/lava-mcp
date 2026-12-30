# Deployment & credentials

How to install, authenticate, and run `lava-mcp` — locally over stdio or as a hosted
HTTPS service. For the full list of environment variables and CLI flags see
[configuration.md](configuration.md).

## Install

```sh
pip install -e .[dev]
```

`lava-mcp --version` prints the installed version. A build that is not a release names
its commit, e.g. `1.0a4.dev4+g2860723`.

## Credentials

The LAVA **target** (`LAVA_URL`) is normally pinned to the instance a deployment
fronts; the **token** is resolved per request. The server stores no per-user token —
each client acts as its own LAVA user, so every general LAVA tool grants exactly what
that user's own token grants. A client that sends no token is anonymous. The server
refuses to start in HTTP mode with `LAVA_TOKEN` or `--token` set, since it would lend
that user's access to every such client.

- **Hosted (HTTP), pinned** — set `LAVA_URL` on the server to the LAVA instance it
  serves. Each connecting client then sends only its own `X-Lava-Token` header; no
  `X-Lava-Url` is needed.
- **Hosted (HTTP), multi-tenant** — leave `LAVA_URL` unset; each client sends both
  `X-Lava-Url` and `X-Lava-Token`, so one server can front many LAVA instances.
- **Local (stdio) mode** — falls back to `LAVA_URL` / `LAVA_TOKEN` in the environment
  (single user).

## Run (stdio, local)

```sh
export LAVA_URL=https://lava.example.com
export LAVA_TOKEN=<your-api-token>
lava-mcp                                  # or: lava-mcp --read-only
```

## Connecting an MCP client

Over stdio the MCP client starts `lava-mcp` itself, so the client only needs the
command line. The examples use a lavacli identity, so no token goes in the client's
config; replace `-i staging` with `LAVA_URL`/`LAVA_TOKEN` in the environment if you
don't use lavacli.

### Reusing a lavacli identity

If you already use lavacli, lava-mcp reads the same `~/.config/lavacli.yaml`
(`$XDG_CONFIG_HOME/lavacli.yaml`). Each identity's `uri` gives the instance and its
`token` (or the password in the `uri`) the API token; LAVA accepts the same token over
REST.

```yaml
# ~/.config/lavacli.yaml
staging:
  uri: https://lava-staging.example.com/RPC2
  username: alice
  token: <your-api-token>
prod:
  uri: https://lava.example.com/RPC2
  username: alice
  token: <your-api-token>
```

```sh
lava-mcp -i staging                # same as LAVA_IDENTITY=staging lava-mcp
lava-mcp -i prod --read-only       # look, don't touch
lava-mcp                           # no URL or identity: tries the `default` identity
```

An explicit `--url`/`--token` (or `LAVA_URL`/`LAVA_TOKEN`) wins over the identity, and
an identity's token is only sent to its own instance. In HTTP mode only the identity's
URL is used. lava-mcp only reads the identity file.

### Claude Code

```sh
claude mcp add lava -- lava-mcp -i staging
claude mcp add lava-prod -- lava-mcp -i prod --read-only
```

### Claude Desktop and other JSON-configured clients

```json
{
  "mcpServers": {
    "lava": {
      "command": "lava-mcp",
      "args": ["-i", "staging"]
    }
  }
}
```

Without lavacli, pass the instance and token in `env` instead:
`"env": { "LAVA_URL": "https://lava.example.com", "LAVA_TOKEN": "..." }`.

### Codex

```toml
# ~/.codex/config.toml
[mcp_servers.lava]
command = "lava-mcp"
args = ["-i", "staging"]
```

### A hosted server

For a hosted server pinned to a LAVA instance, point Claude Code at the HTTP endpoint
and pass only your token:

```sh
claude mcp add --transport http lava https://mcp.example.com/mcp \
  --header "X-Lava-Token: <your-api-token>"
```

If the server is multi-tenant (no `LAVA_URL` set), also pass
`--header "X-Lava-Url: https://lava.example.com"` to choose the instance.

### Alternatively, via lavacli

Installing lava-mcp also adds a `lavacli lava-mcp` command, which runs the same stdio
server for a lavacli identity:

```sh
claude mcp add lava -- lavacli -i staging lava-mcp
```

```json
{
  "mcpServers": {
    "lava": {
      "command": "lavacli",
      "args": ["-i", "staging", "lava-mcp"]
    }
  }
}
```

`--read-only` and `--admin-tools` work here too. It needs a lavacli that loads commands
from other packages (the `lavacli.commands` entry point): the first release after 3.4.0,
or lavacli from its git master until then. lavacli checks the server's version over
XML-RPC before it runs any command, so the instance's XML-RPC API must be reachable;
lava-mcp itself then uses only the REST API.

## Run as a hosted service (HTTPS via Caddy)

The [interactive board sessions](board-sessions.md), [serial console](serial-console.md)
and [artifact store](artifact-store.md) all require the server to be reachable by lab
workers (and, for the console/shell, by humans), so those features only work in hosted
mode. `docker compose` brings up the MCP server behind Caddy (automatic HTTPS) and
exposes the SSH board-session gateway:

```sh
cp .env.example .env      # set LAVA_URL, LAVA_MCP_DOMAIN, LAVA_MCP_GATEWAY_HOST, ...
docker compose up -d
```

- Agents connect to `https://$LAVA_MCP_DOMAIN/mcp` (streamable-HTTP transport).
- In-job containers and humans reach the SSH gateway over the WebSocket transport at
  `wss://$LAVA_MCP_DOMAIN/mcp/gateway-ssh` — a WebSocket route on the MCP app itself
  (same port as `/mcp`, so Caddy's existing `/mcp` route serves it). Set
  `LAVA_MCP_GATEWAY_WS_URL` to that URL; clients use the `lava-ws-proxy` ProxyCommand (python3 + `websockets`), served by the MCP at `/mcp/gateway-proxy`.
- The [artifact store](artifact-store.md) routes ride the same `/mcp*` path under
  `/mcp/artifacts` (uploads/downloads over 443).

Or run the HTTP transport directly:

```sh
lava-mcp --transport streamable-http --host 0.0.0.0 --port 8000 --gateway
```

## Container image

The `Dockerfile` builds the hostable server. It installs `git` and `ca-certificates`
because the [LAVA source/docs mirror](lava-source-docs.md) clones the deployed LAVA
source with `git`.
