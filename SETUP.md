# SETUP.md — agent setup instructions for brain-mcp

**You are an AI agent setting up brain-mcp for the user.** Execute these steps in
order. They are idempotent and cross-platform (Windows / macOS / Linux). Only ask
the user where a step explicitly says to ask. Use the repo root as the working
directory. Use the `.venv` Python for all installs and runs.

---

### Step 1 — OS & Python, create venv

- Detect the OS. Find a Python ≥ 3.10 (`python --version` / `python3 --version`).
- Create a virtual environment in the repo: `python -m venv .venv`.
- Determine the venv Python path:
  - Windows: `.venv\Scripts\python.exe`
  - macOS/Linux: `.venv/bin/python`
- Use `<venv-python>` for everything below.

### Step 2 — Install dependencies

```
<venv-python> -m pip install --upgrade pip
<venv-python> -m pip install -r requirements.txt
```

### Step 3 — Ensure Ollama + embedding model

- GET `http://localhost:11434`. If unreachable and the `ollama` binary is not
  installed, **ask the user**: "Ollama isn't installed — should I install it for
  you?" If they say yes, install it yourself (do not just tell them how):
  - Windows (PowerShell): `irm https://ollama.com | iex`
  - Linux: `curl -fsSL https://ollama.com/install.sh | sh`
  - macOS: `brew install ollama` (or direct them to https://ollama.com)
- Start it (`ollama serve` in the background) and re-check until reachable.
- Check the model: if `nomic-embed-text` is missing, run
  `ollama pull nomic-embed-text`.
- **Keep the model warm (critical — known issue).** Ollama unloads the
  embedding model after ~4 min idle; the next call then pays a 10–30s cold
  reload, which made brain tool calls *hang*. Two layers protect against this
  and `brain_cli.py setup` applies both:
  1. Every embed call passes `keep_alive=-1` (in `server.py`, durable).
  2. `OLLAMA_KEEP_ALIVE=-1` is persisted as a user env var **and** passed into
     the MCP server registration's `env` block, so the `serve` process always
     inherits it.
  Diagnostic note: `size_vram=0` in `ollama ps`/`/api/ps` is a reporting bug in
  some Ollama versions — judge by latency (~38ms warm vs ~2.2s cold), not that
  field. Multiple Ollama processes can fight each other; kill all + restart for
  a clean state.

`brain_cli.py setup` already does all of the above interactively (it asks for
consent before installing).

### Step 4 — Detect & choose the vault

- Run: `<venv-python> brain_cli.py detect`
- If **one** vault → confirm with the user it is the right notes folder.
- If **many** → list them and ask the user which one.
- If **none** and Obsidian is not installed → **ask the user**: "No vault found
  and Obsidian isn't installed — should I install Obsidian for you?" If yes,
  install it yourself:
  - Windows: `winget install --id Obsidian.Obsidian -e`
  - Linux: `sudo snap install obsidian --classic` (or download the .deb from
    https://obsidian.md and `sudo apt install ./obsidian_*.deb`)
  - macOS: `brew install --cask obsidian`
  Then have the user create/open a vault and re-detect.
- If **none** but Obsidian exists → ask the user for an absolute path to their
  notes folder.
- Persist it: `<venv-python> brain_cli.py config --vault "<PATH>"`

### Step 5 — Register the MCP server (user-scoped)

Prefer the Claude Code CLI (user scope, so every project/client sees it):

```
claude mcp add brain --scope user -- <venv-python> <repo>/brain_cli.py serve
```

If the `claude` CLI is not available, register manually:

- **Claude Code / `.mcp.json`**: see `.mcp.json.example`. For user scope, add the
  same `mcpServers.brain` block to your user `settings.json`:
  - Windows: `%APPDATA%\Claude\settings.json` (Claude Code: `~/.claude.json`)
  - macOS: `~/Library/Application Support/Claude/`
  - Linux: `~/.config/Claude/`
- **Claude Desktop**: `claude_desktop_config.json`
  - Windows: `%APPDATA%\Claude\claude_desktop_config.json`
  - macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- **Cursor**: `~/.cursor/mcp.json` (or project `.cursor/mcp.json`).

The command is always: `<venv-python> <repo>/brain_cli.py serve`.

**Other AI CLI tools.** After the Claude registration, `brain_cli.py setup`
asks the user whether to also register the brain MCP for **Codex, Gemini CLI,
Cursor, or Windsurf**. If they say yes, it writes the correct config for each
chosen tool (merging, never clobbering existing servers):

| Tool | Config file |
|------|-------------|
| OpenAI Codex CLI | `~/.codex/config.toml` (`[mcp_servers.brain]`) |
| Gemini CLI | `~/.gemini/settings.json` (`mcpServers.brain`) |
| Cursor | `~/.cursor/mcp.json` (`mcpServers.brain`) |
| Windsurf | `~/.codeium/windsurf/mcp_config.json` (`mcpServers.brain`) |

This can be re-run any time, standalone:
`<venv-python> brain_cli.py mcp` (interactive) or
`<venv-python> brain_cli.py mcp --client codex --client cursor`.

### Step 6 — First index

```
<venv-python> brain_cli.py index
```

Print the returned stats (`files`, `chunks_updated`, `elapsed_s`).

### Step 7 — Verify

```
<venv-python> brain_cli.py status
```

Then run one smoke test by importing and calling `hybrid_search` (or via the
`reindex`/`status` flow) and report the indexed file/chunk counts.

### Step 8 — Finish

Tell the user to **restart their MCP client** so the `brain` server loads, then
list the available `brain` tools (see README's tool table).
