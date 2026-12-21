# AGENTS.md

Rules for AI coding agents working on lava-mcp, on top of everything in
[CONTRIBUTING.md](CONTRIBUTING.md). Read and follow that first.

- A commit containing code written in whole or in part by an AI or LLM tool carries
  an `Assisted-by: LLM` line before its `Signed-off-by`, as in LAVA. It isn't needed
  when a tool only reformatted or sorted imports.
- Write code that looks as if a person wrote it, and keep commit messages concise.
- Never print a secret in tool output, logs or anything you write. Refer to tokens
  by their environment variable name.
- The human who submits agent-written code is responsible for it, and must have
  read and understood it.
