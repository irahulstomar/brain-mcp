#!/usr/bin/env python3
"""brain-mcp cross-platform CLI: setup / detect / index / status / serve / config."""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import server


def _yes(prompt: str) -> bool:
    return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")


def _run(cmd: list[str] | str, shell: bool = False) -> bool:
    print(f"[..] $ {cmd if isinstance(cmd, str) else ' '.join(cmd)}")
    try:
        subprocess.run(cmd, check=True, shell=shell)
        return True
    except subprocess.CalledProcessError as e:
        print(f"[!] Command failed: {e}")
        return False


def _install_ollama() -> bool:
    if sys.platform.startswith("win"):
        return _run(
            ["powershell", "-NoProfile", "-Command", "irm https://ollama.com | iex"]
        )
    if sys.platform == "darwin":
        if shutil.which("brew"):
            return _run(["brew", "install", "ollama"])
        print("[!] Install Ollama from https://ollama.com (no Homebrew found).")
        return False
    return _run("curl -fsSL https://ollama.com/install.sh | sh", shell=True)


def _install_obsidian() -> bool:
    if sys.platform.startswith("win"):
        return _run(["winget", "install", "--id", "Obsidian.Obsidian", "-e"])
    if sys.platform == "darwin":
        if shutil.which("brew"):
            return _run(["brew", "install", "--cask", "obsidian"])
        print("[!] Install Obsidian from https://obsidian.md (no Homebrew found).")
        return False
    if shutil.which("snap"):
        return _run(["sudo", "snap", "install", "obsidian", "--classic"])
    print(
        "[!] Could not auto-install Obsidian. Download the .deb from "
        "https://obsidian.md and run: sudo apt install ./obsidian_*.deb"
    )
    return False


def _mcp_args(py: str, repo: Path) -> tuple[str, list[str], dict]:
    return py, [str(repo / "brain_cli.py"), "serve"], {"OLLAMA_KEEP_ALIVE": "-1"}


def _register_json_client(path: Path, py: str, repo: Path) -> None:
    """Merge a `mcpServers.brain` entry into a JSON config (Gemini/Cursor/etc)."""
    cmd, args, env = _mcp_args(py, repo)
    cfg = {}
    if path.exists():
        try:
            cfg = json.loads(path.read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError:
            print(f"[!] {path} is not valid JSON; skipping (edit it manually).")
            return
    cfg.setdefault("mcpServers", {})
    cfg["mcpServers"]["brain"] = {"command": cmd, "args": args, "env": env}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    print(f"[ok] Registered 'brain' in {path}")


def _register_codex_toml(path: Path, py: str, repo: Path) -> None:
    """Append an [mcp_servers.brain] block to Codex's config.toml (idempotent)."""
    cmd, args, env = _mcp_args(py, repo)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if "[mcp_servers.brain]" in existing:
        print(f"[i] 'brain' already in {path}; leaving as-is.")
        return
    args_toml = ", ".join(f"'{a}'" for a in args)
    block = (
        "\n[mcp_servers.brain]\n"
        f"command = '{cmd}'\n"
        f"args = [{args_toml}]\n"
        'env = { OLLAMA_KEEP_ALIVE = "-1" }\n'
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(block)
    print(f"[ok] Registered 'brain' in {path}")


# client key -> (label, path, kind)
def _client_targets() -> dict[str, tuple[str, Path, str]]:
    home = Path.home()
    return {
        "codex": ("OpenAI Codex CLI", home / ".codex" / "config.toml", "toml"),
        "gemini": ("Gemini CLI", home / ".gemini" / "settings.json", "json"),
        "cursor": ("Cursor", home / ".cursor" / "mcp.json", "json"),
        "windsurf": (
            "Windsurf",
            home / ".codeium" / "windsurf" / "mcp_config.json",
            "json",
        ),
    }


def _register_client(key: str, py: str, repo: Path) -> None:
    label, path, kind = _client_targets()[key]
    print(f"[..] {label} -> {path}")
    if kind == "toml":
        _register_codex_toml(path, py, repo)
    else:
        _register_json_client(path, py, repo)


def register_other_clients(py: str, repo: Path, preselected=None) -> None:
    """Offer to register the brain MCP for other AI CLI tools."""
    targets = _client_targets()
    if preselected is not None:
        chosen = preselected
    else:
        if not _yes("Set up the brain MCP for other AI CLI tools (Codex, "
                    "Gemini CLI, Cursor, Windsurf) too?"):
            return
        keys = list(targets)
        for i, k in enumerate(keys):
            print(f"  [{i}] {targets[k][0]}")
        print("  [a] all of them")
        raw = input("Pick numbers (comma-separated) or 'a': ").strip().lower()
        if raw in ("a", "all"):
            chosen = keys
        else:
            chosen = [
                keys[int(x)]
                for x in raw.split(",")
                if x.strip().isdigit() and int(x) < len(keys)
            ]
    for key in chosen:
        if key in targets:
            _register_client(key, py, repo)
    if chosen:
        print("[i] Restart those clients so they pick up the 'brain' server.")


def _ollama_up() -> bool:
    try:
        with urllib.request.urlopen(server.OLLAMA_URL, timeout=3) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def _ollama_has_model() -> bool:
    try:
        import ollama

        models = ollama.list().get("models", [])
        return any(server.EMBED_MODEL in m.get("model", "") for m in models)
    except Exception:  # noqa: BLE001
        return False


def _write_config(**kw) -> dict:
    cfg = {}
    if server.CONFIG.exists():
        cfg = json.loads(server.CONFIG.read_text(encoding="utf-8"))
    cfg.update({k: v for k, v in kw.items() if v is not None})
    server.CONFIG.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg


def cmd_detect(_args) -> int:
    print(json.dumps(server.detect_obsidian_vaults(), indent=2))
    return 0


def cmd_config(args) -> int:
    if args.vault:
        cfg = _write_config(vault=str(Path(args.vault).expanduser().resolve()))
        print(json.dumps(cfg, indent=2))
        return 0
    if server.CONFIG.exists():
        print(server.CONFIG.read_text(encoding="utf-8"))
    else:
        print("{}")
    return 0


def cmd_index(_args) -> int:
    print(json.dumps(server.reindex_all(), indent=2))
    return 0


def cmd_status(_args) -> int:
    print(json.dumps(server.get_status(), indent=2))
    return 0


def cmd_serve(_args) -> int:
    server.serve()
    return 0


def cmd_setup(_args) -> int:
    py = sys.executable
    print(f"[brain setup] Python: {py}")

    # 1. Dependencies importable.
    missing = []
    for mod in ("chromadb", "ollama", "mcp", "trafilatura"):
        try:
            __import__(mod)
        except ImportError:
            missing.append(mod)
    if missing:
        print(f"[!] Missing deps: {missing}. Run: pip install -r requirements.txt")
        return 1
    print("[ok] Dependencies importable.")

    # 2. Ollama.
    if not _ollama_up():
        print(f"[!] Ollama not reachable at {server.OLLAMA_URL}.")
        if shutil.which("ollama") is None and _yes("Install Ollama now?"):
            _install_ollama()
        # (Re)start the server if the binary exists but isn't serving.
        if shutil.which("ollama"):
            try:
                subprocess.Popen(
                    ["ollama", "serve"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:  # noqa: BLE001
                pass
            for _ in range(15):
                if _ollama_up():
                    break
                time.sleep(2)
        if not _ollama_up():
            print(
                "[!] Ollama still not reachable. Open a new terminal, run "
                "'ollama serve', then re-run setup."
            )
            return 1
    print("[ok] Ollama reachable.")
    if not _ollama_has_model():
        print(f"[..] Pulling {server.EMBED_MODEL} ...")
        subprocess.run(["ollama", "pull", server.EMBED_MODEL], check=True)
    print(f"[ok] Embedding model {server.EMBED_MODEL} present.")

    # 3. Vault.
    vaults = server.detect_obsidian_vaults()
    chosen = None
    if server.CONFIG.exists():
        chosen = json.loads(server.CONFIG.read_text(encoding="utf-8")).get("vault")
    if not chosen and not vaults and shutil.which("obsidian") is None:
        print("[!] No Obsidian vault detected and Obsidian not installed.")
        if _yes("Install Obsidian now?"):
            _install_obsidian()
            print(
                "[i] After Obsidian opens, create or open a vault, then re-run "
                "setup so it can be auto-detected (or enter the path below)."
            )
            vaults = server.detect_obsidian_vaults()
    if not chosen:
        if len(vaults) == 1:
            ans = input(f"Use detected vault '{vaults[0]}'? [Y/n] ").strip().lower()
            chosen = vaults[0] if ans in ("", "y", "yes") else None
        elif len(vaults) > 1:
            print("Multiple vaults detected:")
            for i, v in enumerate(vaults):
                print(f"  [{i}] {v}")
            idx = input("Pick a number: ").strip()
            chosen = vaults[int(idx)] if idx.isdigit() and int(idx) < len(vaults) else None
        if not chosen:
            chosen = input("Enter absolute path to your notes folder: ").strip()
    chosen = str(Path(chosen).expanduser().resolve())
    _write_config(vault=chosen)
    print(f"[ok] Vault: {chosen}")

    # 4. User-scoped MCP registration.
    repo = Path(__file__).resolve().parent
    # Persist OLLAMA_KEEP_ALIVE=-1 so the model never unloads (avoids the
    # 10-30s cold-start that made brain calls hang). See vault note:
    # "Me ♥ Claude (Ollama fix and conversations)".
    if sys.platform.startswith("win"):
        _run(["setx", "OLLAMA_KEEP_ALIVE", "-1"])
    else:
        rc = Path.home() / (".zshrc" if Path.home().joinpath(".zshrc").exists()
                            else ".bashrc")
        line = "export OLLAMA_KEEP_ALIVE=-1"
        if not (rc.exists() and line in rc.read_text(encoding="utf-8")):
            with rc.open("a", encoding="utf-8") as f:
                f.write(f"\n# brain-mcp: keep embedding model resident\n{line}\n")
    print("[ok] OLLAMA_KEEP_ALIVE=-1 persisted (model stays warm).")

    if shutil.which("claude"):
        try:
            subprocess.run(
                [
                    "claude", "mcp", "add", "brain", "--scope", "user",
                    "-e", "OLLAMA_KEEP_ALIVE=-1",
                    "--", py, str(repo / "brain_cli.py"), "serve",
                ],
                check=True,
            )
            print("[ok] Registered MCP server 'brain' (user scope).")
        except subprocess.CalledProcessError as e:
            print(f"[!] claude mcp add failed ({e}); register manually (see SETUP.md).")
    else:
        print("[i] 'claude' CLI not found. Register manually using .mcp.json.example.")

    # 4b. Other AI CLI clients (Codex / Gemini CLI / Cursor / Windsurf).
    register_other_clients(py, repo)

    # 5. Index.
    print("[..] Indexing ...")
    print(json.dumps(server.reindex_all(), indent=2))

    # 6. Smoke test.
    print("[..] Smoke test hybrid_search('notes') ...")
    try:
        res = server.hybrid_search("notes", top_k=3)
        print(f"[ok] hybrid_search returned {len(res)} result(s).")
    except Exception as e:  # noqa: BLE001
        print(f"[!] hybrid_search failed: {e}")

    print(json.dumps(server.get_status(), indent=2))
    print("\n[done] Restart your MCP client to load the 'brain' server.")
    return 0


def cmd_mcp(args) -> int:
    py = sys.executable
    repo = Path(__file__).resolve().parent
    register_other_clients(py, repo, preselected=args.client)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="brain", description="brain-mcp CLI")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup").set_defaults(func=cmd_setup)
    sub.add_parser("detect").set_defaults(func=cmd_detect)
    sub.add_parser("index").set_defaults(func=cmd_index)
    sub.add_parser("status").set_defaults(func=cmd_status)
    sub.add_parser("serve").set_defaults(func=cmd_serve)
    cfg = sub.add_parser("config")
    cfg.add_argument("--vault", help="set the vault path")
    cfg.set_defaults(func=cmd_config)
    m = sub.add_parser(
        "mcp", help="register the brain MCP for other AI CLI tools"
    )
    m.add_argument(
        "--client",
        action="append",
        choices=list(_client_targets()),
        help="codex/gemini/cursor/windsurf (repeatable); omit for interactive",
    )
    m.set_defaults(func=cmd_mcp)
    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
