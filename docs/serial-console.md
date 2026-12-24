# Direct serial console via ser2net

Where [`attach_shell`](board-sessions.md) gives you the board's *userspace* (it needs a
booted, networked board), a **serial console** is the board's actual UART — boot/kernel/
panic logs, works with no DUT networking, and the login prompt itself. Reach for it to
interact with the booted board directly: drive tests and run commands live at the
console *without writing a LAVA test definition*, watch the boot, or work with the
bootloader/login prompt.

Many LAVA labs front the UART with [ser2net](https://github.com/cminyard/ser2net) (the
device dict's `connection_command` is `telnet <ser2net-host> <port>`), and LAVA drives
boot over that same console. Only ser2net (telnet) consoles can be proxied.

Requires hosted mode with the gateway enabled — see [deployment.md](deployment.md).

## Why a proxy is needed

The container LAVA runs your test/session in generally can't reach the lab's ser2net
endpoint, so a sibling **LAVA Test Services** container (`interactive/ser2net-proxy/`)
on the dispatcher network relays the UART out. This applies to **any** job that connects
to the serial console — not just interactive ones. Console access therefore needs a
device that allows Test Services (`allow_test_services: true` in the device dict — check
with `check_serial_console_support`).

## Two ways to reach the console

### Alongside a board session

`open_board_session(console=true)` adds and wires the proxy automatically; you just call
`attach_console(console_session_id)`. See [board-sessions.md](board-sessions.md).

### With your own deploy+boot job (Mode 2)

Used with a LAVA job that deploys and boots an image and runs its test *on the board*
(no device-attached container). Build the deploy+boot job exactly as in the
[standard workflow](lava-jobs.md) — adapt a `find_boot_template` match and **keep its
artifact auth** — then add the console proxy on top.

You don't need an example: `open_console_session` returns the exact `services` action,
the console-ready action, and the `environment:` values to add (in its `add_to_job`
field).

Flow:

1. `check_serial_console_support(hostname)` — confirm the device allows Test Services and
   has a console the proxy can reach.
2. `open_console_session(device_type)` refuses if no board of that type has such a
   console (QEMU devices have none), so you don't submit a job for nothing. It mints a session and returns a `job_environment` block. Add it
   to your deploy-and-boot job's top-level `environment:`, include the
   `interactive/ser2net-proxy` **services** block as the first action, and set the
   `SER2NET_*` vars for your lab. Submit the job.
3. The proxy starts at the beginning of the job, relays the console **read-only** while
   LAVA drives the boot, and dials **out** (`ssh -R`) to the gateway. When your
   console-ready test echoes the sentinel (`LAVA_MCP_CONSOLE_WRITABLE`), the proxy
   enables writes.
4. Poll `check_console_ready(job_id, session_id=...)` from just after submit until
   `ready: true` (instead of reading logs). Each call also tells the proxy which board's
   console to relay; one that only does so after the board has booted misses the boot
   log and the sentinel, so the server passes the sentinel on from the job log. Then
   call `attach_console(session_id)`; `console_wired: false` means the proxy has not
   been reached yet, so the console would carry nothing. It offers **two ways** to attach (the reply explains
   both): (A) a one-step `connect_script`, which fetches its key from a one-time URL on its
   first run — `python3 <file>` opens the console, wrap with `socat` for a raw PTY; or (B) a
   websocat-style path — `ssh_W_command` with the key from `key_fetch_command`, using the `lava-ws-proxy` `ProxyCommand` (a drop-in for `websocat`, fetched from the
   `ws_proxy` URL). Either tunnels to the gateway over `wss://.../mcp/gateway-ssh` — you
   get the live UART, bridged through the gateway on a loopback-only port. See
   [board-sessions.md](board-sessions.md#two-ways-to-connect-and-the-websocat-drop-in).
5. `close_console_session(session_id, result="complete", reason="")` revokes access
   and ends the job from the board's shell: `exit` for `Complete`, or `lava-test-raise`
   with `reason` for `Incomplete`. It waits up to 3 minutes for the job to finish,
   cancels it only if it doesn't, and reports how it ended and the final job state.
   This needs the console-ready action `open_console_session` returns; pass
   `end_job=false` to leave the job running. Ending the job tears down the proxy. A
   console opened with `open_board_session(console=true)` is ended by
   `close_board_session`.

```mermaid
sequenceDiagram
    actor Human
    participant MCP as lava-mcp + gateway
    participant Proxy as ser2net-proxy<br/>(Test Services, in lab)
    participant Ser2net as ser2net → board UART

    Human->>MCP: open_console_session() → job_environment
    Note over Human: embed in a deploy+boot job<br/>with the services block, submit
    Proxy->>Ser2net: connect to the console (read-only)
    Proxy->>MCP: dial out ssh -R over wss (lava-ws-proxy, loopback reverse port)
    Note over Proxy: console-ready sentinel → enable writes
    Human->>MCP: attach_console(session_id) → ssh -W command
    Human->>MCP: ssh -W (wss via lava-ws-proxy, human key)
    MCP->>Proxy: tunnel to the relay
    loop live serial console
        Human->>Ser2net: keystrokes (via gateway → proxy)
        Ser2net-->>Human: boot/kernel logs + shell output
    end
    Human->>MCP: close_console_session(session_id)
```

## Console handoff wrinkle

ser2net must allow the proxy's concurrent connection. The console-ready action
`open_console_session` returns holds the job open with an interactive shell (LAVA
tolerates a silent console — a test-shell expect timeout just loops, so no keepalive is
needed); the user ends the session by exiting the shell.

## Getting artifacts to the board first

`open_console_session` accepts `downloads=[{"url", "headers"}]` too, so LAVA fetches
token-guarded artifacts (with your header/token) into the job before the console step.
See the [artifact store](artifact-store.md).

## Tools

`check_serial_console_support`, `open_console_session`, `check_console_ready`,
`attach_console`, `close_console_session`.
