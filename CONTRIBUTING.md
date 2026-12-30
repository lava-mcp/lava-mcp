# Contributing to lava-mcp

lava-mcp is an MCP server for a LAVA instance, under the MIT licence. These rules
apply to every contributor, whether a change is written by hand or with tools.

## What lava-mcp talks to

- **REST API only.** lava-mcp talks to LAVA through its REST API (`/api/v0.2/`) and
  nothing else. Never use XML-RPC. If something has no REST equivalent, propose the
  REST addition to LAVA, and keep a fallback in lava-mcp until it is released.
- **Stock LAVA first.** lava-mcp must work against stock upstream LAVA. A server
  feature that only some LAVA builds have is optional: detect it and fall back,
  never require it.

## Safety

- **No secrets anywhere.** Never put tokens, keys or passwords in logs, test output,
  commits, PR text or issue comments. Tests use fake values. A tool that has to
  return a secret (a session key, an upload token) says so in its description, and
  nothing else repeats it.
- **Safe by default.** Every tool has a title and annotations saying whether it
  reads, writes or destroys (`_TOOL_INFO` in `lava_mcp/server.py`), so a client can
  ask before running one that changes things. Admin tools are off unless the operator
  turns them on. The everyday destructive tools (`cancel_job`, the close-session
  tools, `delete_artifact`) are on by default. They act with
  the caller's own LAVA permissions, and sessions and artifacts only by their owner. Read-only mode removes every tool that writes. An
  admin write refuses to overwrite something that changed since it was read.
- Check a change against a non-production LAVA instance before it is released.
  Never test a tool that writes against a production instance.

## Writing code

- Write everything from scratch, working from LAVA's documentation and APIs.
- Prefer readable over short: clear names, plain control flow, no clever one-liners.
- Every function has a docstring saying what it does, in a sentence or two. Test
  functions are exempt: the test's name says what it checks.
- Linting follows upstream LAVA: ruff, pylint, pyupgrade, codespell, bandit and the
  standard pre-commit hooks, configured in `pyproject.toml`.
- Every change comes with unit tests in `tests/`, with LAVA's HTTP API mocked
  (`responses`). Tests never need network access or a real LAVA.
- Update the README tool list and the matching page in `docs/` in the same PR.

## Submitting

- One change per PR. Keep commit messages and PR descriptions short: what changed
  and why. Sign off your commits (`git commit -s`).
- CI runs the lint checks, and `pytest` on Python 3.11, 3.13 and 3.15. All must pass
  before merge.
- Whoever submits a change takes responsibility for it: they have read it,
  understand it and answer for it, however it was written.

## Releasing

Tag a commit on master and push the tag to GitHub. There is no version to bump;
the package takes its version from the tag.

## Running it

```sh
pip install -e ".[dev]"
python -m pytest -q
pre-commit run --all-files

# a local server over stdio, read-only while you experiment
export LAVA_URL=https://lava.example.com
export LAVA_TOKEN=...            # or: lava-mcp -i <lavacli identity>
lava-mcp --read-only
```

All settings are described in `docs/configuration.md`.
