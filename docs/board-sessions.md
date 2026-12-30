# Interactive board sessions (SSH gateway)

A board session is a shell in a container running *next to* the board (on the worker) —
**not** a shell on the board itself. Use it for host-side work against the device:
flashing, `fastboot`/`adb`, `qdl`, and bring-up. It needs the board's USB exposed to the
container.

This is the exception, not the default — prefer a normal
[deploy/boot/test job](lava-jobs.md) unless you specifically need live, manual control.
The sweet spot is an **iterative loop on one held board** (e.g. bisecting a regression)
where you repeatedly flash and/or boot changing artifacts and inspect the result,
without re-queuing a fresh job each round. For a single fixed run, prefer a normal job.

Requires hosted mode with `--gateway` (or `LAVA_MCP_GATEWAY_ENABLED=true`) and
`LAVA_MCP_GATEWAY_WS_URL` set — see [deployment.md](deployment.md).

## How it works

The server runs an in-process SSH rendezvous fronted by a WebSocket bridge.
`open_board_session` submits a LAVA job that runs a device-attached container; the
container dials **out** (`ssh -R`, tunnelled over `wss://.../mcp/gateway-ssh` via
the bundled `lava-ws-proxy` ProxyCommand) to the gateway, so no inbound access to the worker is needed. The asyncssh
listener is loopback-only and reachable exclusively through the bridge; there is no
direct SSH port.

```mermaid
sequenceDiagram
    actor Agent as Agent (MCP client)
    participant MCP as lava-mcp + SSH gateway
    participant LAVA as LAVA scheduler
    participant Board as Board container<br/>(on lab worker)

    Agent->>MCP: open_board_session(device_type)
    Note over MCP: mint per-session ed25519 keypair,<br/>allocate reverse port, create session
    MCP->>LAVA: submit_job (interactive job,<br/>key + gateway ws url + reverse port)
    LAVA->>Board: schedule on a worker with the board,<br/>run device-attached container
    Board->>MCP: ssh -R reverse_port:localhost:22<br/>(over wss via lava-ws-proxy, auth with session key)
    Note over MCP: validate key, accept reverse forward,<br/>mark session "connected"
    MCP-->>Agent: session connected

    Agent->>MCP: run_in_session(session_id, command)
    MCP->>Board: ssh back through tunnel<br/>(127.0.0.1:reverse_port), run command
    Board-->>MCP: exit status + stdout/stderr
    MCP-->>Agent: command output

    Agent->>MCP: close_board_session(session_id, result)
    MCP->>Board: lava-session-end (the job ends itself)
    MCP->>LAVA: wait for the job to finish (cancel only if it doesn't)
```

Tools:

- `open_board_session(device_type)` — reserves a board, submits the job, waits for the
  container to dial back. Returns the `session_id` and `connected: true`.
- `run_in_session(session_id, command)` — runs one command on the board's container
  (`qdl`, `fastboot`, `adb`, any shell); returns exit status, stdout and stderr.
- `attach_shell(session_id)` — a live interactive PTY (see below).
- `close_board_session(session_id, result="complete", reason="")` — ends the job and
  frees the board. The container ends its own job, `Complete` by default, or
  `Incomplete` with `result="incomplete"` and `reason` as the failure comment. The
  server waits up to 3 minutes for the job to finish and cancels it only if it
  doesn't, or straight away if it can't log in to the container; the reply says which (`ended_by`: `session` or `cancel`) and gives the
  job's final `job_state`, `job_health` and `failure_comment`. An Incomplete job also
  gets `job_error`, the error_type and error_msg of its `lava/job` result, where the
  reason given here ends up.
- `list_board_sessions()` — your open sessions.

The container image + test definition live in this repo under `interactive/` (published
to `ghcr.io/lava-mcp/lava-mcp/interactive` and fetched from this repo by the lab worker);
the parameter contract is in `lava_mcp/jobs.py`.

### Server restarts

With `LAVA_MCP_SESSION_DIR` set, sessions and the gateway host key are saved to disk
and reloaded on start, so a restart of the server doesn't end them: the board or
console container keeps redialling (autossh, backoff capped at 60 s) and picks up where
it left off. Without it, or for a session the server no longer knows, the container's
dial is refused and it ends its own job after 3 refusals
(`LAVA_GATEWAY_AUTH_DENIED_LIMIT`), freeing the board. Saved sessions older than a day
are dropped on load.

A session whose tunnel drops shows as `disconnected` until the container redials.
`list_board_sessions` checks each of your sessions' LAVA jobs and drops the ones whose
job has finished, so a job that ended without `close_*` (timeout, cancelled in LAVA)
doesn't linger.

## Build tooling at runtime

The container is **Debian** (running as root), so a session can `apt-get` or build
whatever tooling it needs at runtime — you're not limited to what's pre-installed. For
example, fetch and build `qdl` from source and detect the attached board:

```sh
apt-get update && apt-get install -y git build-essential pkg-config \
    libusb-1.0-0-dev libxml2-dev
git clone https://github.com/linux-msm/qdl && make -C qdl
# With the board in EDL (Emergency Download) mode it enumerates as
# "vendor HS-USB QDLoader 9008" (05c6:9008) — confirm it's attached:
lsusb | grep -i '05c6:9008'
# the freshly built ./qdl/qdl can now flash it (prog + rawprogram/patch XMLs)
```

This is the point of the container-beside-the-board approach: you control *how* the
board is driven from the host — including trying a newer or custom flashing tool than
the one baked into the image.

## Power / recovery control

A board session runs in a container next to the board and has no direct power over it.
Instead it asks the dispatcher to run the device's LAVA command on the worker: call
`run_device_command(session_id, name)`, or inside a shell run `lava-device-command
<name>` (aliases: `lava-power-on`, `lava-power-off`, `lava-hard-reset`). Names:
`power_on`, `power_off`, `hard_reset`, `recovery_mode`, `recovery_exit`,
`pre_power_command`, `pre_os_command`, and any device `user_commands` (e.g. USB-port
toggles). This is how you power-cycle a board into EDL for flashing, or recover a wedged
one. It returns the command's exit status (0 = ran).

Two caveats: (a) a power cycle makes the DUT re-enumerate over USB, so wait for its
`lsusb` entry / device nodes to reappear before `adb`/`fastboot`/`qdl`; (b) it needs a
LAVA instance that supports the device-command relay — a non-zero/unavailable result
means the instance lacks it. A session can also record LAVA results with
`lava-signal 'TESTCASE TEST_CASE_ID=x RESULT=pass'`.

## Getting artifacts into the container

Pass token-guarded artifacts as `open_board_session(downloads=[{"url", "headers"}])`:
the server adds a LAVA download action so LAVA fetches them with your header/token and
mounts them at `/lava-downloads` in the container — the container itself cannot
substitute a token. See the [artifact store](artifact-store.md).

## Serial console alongside the shell

`open_board_session(console=true)` also gives you the board's serial console beside the
shell (via `attach_console`). The server adds and wires the ser2net-proxy Test Services
container automatically. See [serial-console.md](serial-console.md) for the console
model.

## Interactive SSH shell for humans (`attach_shell`)

For a live PTY in the board's **container** — not command-at-a-time — call
`attach_shell(session_id)`. This is a shell *next to* the board (not on it), for
controlling how the board is driven from the host — trying different flashing
software/versions, custom `fastboot`/`qdl`/`adb` sequences, or deeper USB debugging of a
board that won't boot. (For the board's own console, use `attach_console`.)

It mints a short-lived keypair, authorises it **both** at the gateway (for the tunnel)
and inside the board container (appended to its `authorized_keys` over the existing
session), and returns a **`connect_script`**: a Python script that opens the shell in
one step. The key itself never appears in the tool result. The script's first run
downloads it from a one-time URL and saves it next to the script as `<file>.key`,
owner-only; later runs reuse that file.

```sh
# save the attach_shell `connect_script` to the given filename (or run the
# returned fetch_command, which downloads the same script), then:
python3 lava-connect-<id>.py        # opens the board shell
```

Each `/mcp/connect/<ticket>` URL serves its file once and expires after 15 minutes, so
a URL left in a transcript or log is useless. Run the script within that time, or call
`attach_shell` again for a fresh one. Don't print the `.key` file, and delete it and
the script when done.
It needs only `python3`, the `websockets` package (Debian/Ubuntu: `apt install
python3-websockets`; anywhere: `pip install websockets`), and `ssh`. Internally it dials
the gateway over `wss://.../mcp/gateway-ssh` using itself as the `ProxyCommand` (a
stdio↔WebSocket relay), then `ProxyJump`s into the container's own sshd — the gateway
forwards but offers no shell of its own, and the container's key is never disclosed.

### Two ways to connect, and the websocat drop-in

`attach_shell`/`attach_console` support two connection styles, and the tool reply spells
out both so an agent can pick:

- **(A) One-step script — `connect_script` (or `fetch_command`), then `connect_command`.** Easiest, and the default for an agent that
  just wants a shell/console. It embeds the ephemeral key *and* the stdio↔wss relay (it
  is its own `ProxyCommand`), so `python3 <file>` connects in one step with nothing else
  to fetch. Use this unless you already drive `ssh` yourself.
- **(B) websocat-style `ProxyCommand` — `lava-ws-proxy`.** For an agent that already has
  an `ssh` pipeline (its own `ssh` invocation, a `socat` wrapper, or a script that used
  `ProxyCommand=websocat`). `lava-ws-proxy` is a **drop-in replacement for websocat** — a
  dependency-light Python relay you use exactly where websocat went:
  `python3 lava-ws-proxy <wss-url>` in place of `websocat -b <wss-url>` (same final URL
  argument, same role). Fetch it from the `ws_proxy` block's URL, fetch the key with
  `key_fetch_command`, and use the returned `ssh_config`/`ssh_W_command`, which already
  name it as the `ProxyCommand`:

```sh
curl -o lava-ws-proxy https://<host>/mcp/gateway-proxy
ssh -F lava-shell-<id>.conf board-<id>   # ssh_config's ProxyCommand runs lava-ws-proxy
```

Both styles need only `python3`, the `websockets` package (Debian/Ubuntu: `apt install
python3-websockets`; anywhere: `pip install websockets`), and `ssh`. (A) fetches the key
when the script first runs; (B) uses the key file `key_fetch_command` downloads. The baked `lava-ws-proxy` copy
runs inside the job containers; the server serves the generic script at
**`<mcp>/gateway-proxy`**. The single source for the script is
[`lava_mcp/wsproxy.py`](../lava_mcp/wsproxy.py).

```mermaid
sequenceDiagram
    actor Human
    participant MCP as lava-mcp + SSH gateway
    participant Board as Board container<br/>(reverse tunnel up, runs sshd)

    Human->>MCP: attach_shell(session_id)
    Note over MCP: mint ephemeral human key,<br/>authorise it at the gateway AND in the container
    MCP->>Board: append human key to authorized_keys<br/>(over the session)
    MCP-->>Human: connect_script (no key) + ssh_config (ProxyJump)
    Human->>MCP: python3 connect_script: GET /mcp/connect/<ticket> (key, served once)

    Human->>MCP: connect (wss via lava-ws-proxy, human key)
    Note over MCP: human role — allow direct-tcpip to<br/>127.0.0.1:reverse_port only
    MCP->>Board: tunnel to the container sshd
    Human->>Board: authenticate as root (human key) → PTY
    loop live interactive shell
        Human->>Board: keystrokes (via gateway tunnel)
        Board-->>Human: terminal output (via gateway tunnel)
    end

    Human->>MCP: close_board_session(session_id)
    Note over MCP: revoke human key, end the job (container destroyed)
```

Human keys expire (`LAVA_MCP_GATEWAY_HUMAN_KEY_TTL`, default 1h) and are revoked on
`close_board_session`. Your source IP must be inside `LAVA_MCP_GATEWAY_ALLOW_IPS` if set.
The fetch commands download under `umask 077`, so the key file is already private, as
ssh requires.

## Driving a session by hand (no agent)

The board-session tools are just MCP calls, so a person can drive the exact same
open → run → close flow by hand with any generic MCP client — no LLM involved. The
quickest is the [MCP Inspector](https://github.com/modelcontextprotocol/inspector):

```sh
npx @modelcontextprotocol/inspector
# In the UI: Transport = Streamable HTTP
#            URL       = https://<LAVA_MCP_DOMAIN>/mcp
#            Header    = X-Lava-Token: <your-api-token>
# (add X-Lava-Url too if the server is multi-tenant)
```

Then invoke `open_board_session` → `run_in_session` → `close_board_session` (or
`attach_shell` for a live PTY). This is command-at-a-time execution over the gateway,
not a live PTY unless you use `attach_shell`.

## Access control

Interactive features are gated (all default to open); the general LAVA-proxy tools are
never gated. Sessions are also gated **per device**: they only run on devices an admin
opted in by tagging with `allow-remote-access` (`LAVA_MCP_REMOTE_ACCESS_TAG`).
`open_board_session` checks up front that the device-type has at least one such device
and fails with an actionable message if not, and every interactive job is pinned to the
tag. See [configuration.md](configuration.md) for the allowlists and
[security.md](security.md) for the full trust model.
