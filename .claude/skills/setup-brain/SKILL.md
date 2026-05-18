---
name: setup-brain
description: Set up the brain-mcp local AI second brain for this user (installs deps, ensures Ollama, detects the Obsidian vault, registers the MCP server, indexes, verifies). Trigger phrases include "set up the brain", "setup brain", "set up brain-mcp", "/setup-brain".
---

# setup-brain

Read `SETUP.md` in the repo root and execute **every step in order**, exactly as
written. It is idempotent and cross-platform.

- Run all commands from the repo root using the `.venv` Python.
- Ask the user **only** where SETUP.md explicitly says to ask (confirming or
  choosing the vault, or when Ollama needs installing).
- Do not skip the verification step.
- When done, tell the user to restart their MCP client and list the available
  `brain` tools.
