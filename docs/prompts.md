# Prompts

lava-mcp offers MCP prompts: ready-made LAVA workflows a client shows as slash
commands. Each one tells the agent which tools to call, in what order, and what to
report. They all start with the same rules: read before acting, ask before anything
that changes state (submitting, cancelling, flashing, opening a session), back every
claim with a job ID and a log line or say "can't tell", and never print tokens, keys
or connect scripts.

| Prompt | Arguments | What it does |
|---|---|---|
| `triage_job` | `job_id` | Work out why a job failed and who should fix it. |
| `compare_jobs` | `good_job_id`, `bad_job_id` | Find what differs between a passing and a failing job. |
| `board_health` | `device` or `device_type` | Check whether a board is healthy, or is the problem. |
| `lab_health` | `device_type`, `hours` (both optional) | Summarise the lab: what's broken, what's queued, what's failing. |
| `choose_boot_template` | `device_type`, `artifact_url` (optional) | Find a known-good job to base a new job on. |
| `verify_build` | `job_id`, `expected` (optional) | Check the job really booted the build it claims to. |
| `board_session` | `device_type`, `device`, `artifact_url`, `console` (all but `device_type` optional) | Get an interactive shell beside a board. Only offered with the gateway, and not in read-only mode. |

The prompts only suggest tool calls: the agent still runs each one with your own LAVA
permissions, and a client that asks before a write still asks.

## Slash commands

Clients name a server's prompts after the server. In Claude Code, with lava-mcp added
as `lava`:

```text
/mcp__lava__triage_job 123456
/mcp__lava__compare_jobs 123450 123456
/mcp__lava__board_health rb1-08
/mcp__lava__lab_health
/mcp__lava__choose_boot_template qcs6490-rb3gen2
/mcp__lava__verify_build 123456 "Linux version 6.18"
/mcp__lava__board_session qcs6490-rb3gen2
```

Arguments are given in order; leave out the optional ones at the end. Other clients
list the prompts in their own prompt or slash-command menu.
