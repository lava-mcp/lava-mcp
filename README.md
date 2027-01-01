# lava-mcp

An [MCP](https://modelcontextprotocol.io) server that exposes a
[LAVA](https://www.lavasoftware.org/) instance to agents (and humans) — letting them
query the board farm, submit and manage test jobs, open interactive sessions to a board,
reach a board's serial console, serve build artifacts to jobs, and read the deployed
LAVA's own docs and source.

It is a thin client over LAVA's REST API (v0.2); point it at any LAVA instance.

## Quick start

```sh
pip install git+https://github.com/lava-mcp/lava-mcp@<release-tag>

export LAVA_URL=https://lava.example.com
export LAVA_TOKEN=<your-api-token>
lava-mcp                                  # stdio, for a local MCP client
lava-mcp -i staging                       # or use a lavacli identity
lava-mcp -i staging --read-only           # only the tools that read
```

To add it to Claude Code, Codex or another MCP client, and to reuse your lavacli
identities, see [Connecting an MCP client](docs/deployment.md#connecting-an-mcp-client).

For a hosted HTTPS deployment (required by the interactive, console and artifact
features) and per-request token handling, see **[docs/deployment.md](docs/deployment.md)**.

## Features

Each feature is documented on its own page:

- **[LAVA jobs & inventory](docs/lava-jobs.md)** — the core proxy: query devices/jobs
  and run the standard deploy/boot/test job. Includes building jobs from templates,
  the "jobs are independent" rules, and searching jobs by metadata. *Start here.*
- **[Interactive board sessions](docs/board-sessions.md)** — a shell in a container
  *next to* the board (flashing, `fastboot`/`adb`/`qdl`, bring-up) over an SSH gateway;
  `run_in_session`, `attach_shell`, and the device-command power/recovery relay.
- **[Serial console](docs/serial-console.md)** — the board's own UART via a ser2net
  proxy: boot/kernel logs and a live console, with or without a deploy+boot job.
- **[Artifact store](docs/artifact-store.md)** — upload a build product the server hosts
  temporarily; LAVA (or a booted device / container) fetches it back, with the secret
  kept out of the job via LAVA remote-artifact tokens.
- **[LAVA docs & source mirror](docs/lava-source-docs.md)** — `read_lava_docs` serves
  the deployed LAVA's documentation and source from a local git mirror at the exact
  deployed ref.
- **[Prompts](docs/prompts.md)** — ready-made workflows a client offers as slash
  commands: triage a job, compare two jobs, check a board or the lab, choose a boot
  template, verify a build, open a board session.
- **[Bug-report inbox](docs/bug-reports.md)** — agents file short, text-only reports
  about lava-mcp/LAVA issues (attributed to their LAVA user) for an operator to review
  and reply to; the filer reads the reply back, so it's a short conversation. Strictly
  size-bounded so it never eats disk.

Supporting docs:

- **[Deployment & credentials](docs/deployment.md)** — install, token handling, stdio vs
  hosted, docker compose + Caddy.
- **[Configuration reference](docs/configuration.md)** — every environment variable and
  CLI flag.
- **[Security model](docs/security.md)** — gateway trust model, enforced controls, and
  operator responsibilities.
- **[Roadmap](docs/roadmap.md)** — design notes and future work.

## Tools

Read/observe: `whoami`, `version`, `list_devices`, `get_device`,
`get_device_dictionary`, `get_qdl_info`, `list_device_types`, `list_workers`, `list_tags`,
`list_jobs` (by device, health check, metadata), `get_job`, `get_job_definition`, `get_job_logs` (with `tail`), `get_job_log_count`, `get_job_configuration`, `get_job_results`, `find_job_errors`, `get_job_stats`,
`get_queue`, `get_running`, `get_lab_health`, `find_boot_template`, `validate_job`,
`list_remote_artifact_tokens`.

Write: `submit_job`, `cancel_job`, `resubmit_job`. These, and the session close and
`extend_artifact`/`delete_artifact` tools, are on by default; admin tools are not.

`--read-only` leaves only the tools that read: it drops the write and admin tools, every
board session and console tool, and `create_artifact_upload`/`extend_artifact`/`delete_artifact`. Every
tool carries MCP annotations saying whether it reads, writes or destroys, so a client
can also ask before running the ones that change things.

Admin (only with `--admin-tools`, never with `--read-only`): `get_admin_file` and
`set_admin_file` for device dictionaries, device-type templates and health checks,
and worker dispatcher config and env; `set_device_health`, `set_worker_health`.
`set_admin_file` takes the sha256 `get_admin_file` returned and writes nothing if the
file has changed since.

Interactive board sessions (hosted gateway mode): `open_board_session`, `run_in_session`,
`attach_shell`, `run_device_command`, `close_board_session`, `list_board_sessions`.

Serial console (hosted gateway mode): `check_serial_console_support`,
`open_console_session`, `check_console_ready`, `attach_console`, `close_console_session`.

Artifact store (hosted mode, when enabled): `create_artifact_upload`, `list_artifacts`,
`extend_artifact`, `delete_artifact`.

LAVA docs & source: `read_lava_docs`, from a local mirror when `LAVA_SOURCE_REPO` is
set, otherwise fetched from upstream LAVA's GitLab project at the instance's version.

Bug reports (on by default): `report_bug`, `my_bug_reports` (read your own + any reply);
operators also get `list_bug_reports`, `respond_bug_report`, `resolve_bug_report`,
`purge_bug_report`.

Prompts: `triage_job`, `compare_jobs`, `board_health`, `lab_health`,
`choose_boot_template`, `verify_build`, and `board_session` with the gateway. See
[docs/prompts.md](docs/prompts.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md), and [AGENTS.md](AGENTS.md) for AI coding
agents.

## License

MIT — see [LICENSE](LICENSE).
