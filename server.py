"""brain-mcp: a local, private "second brain" MCP server.

Exposes a folder of Markdown notes (Obsidian vaults or any Markdown folder) to
any MCP-compatible AI client over stdio. Hybrid search (semantic + keyword),
incremental self-healing indexing, read/write tools. Everything local & free:
Ollama for embeddings, Chroma for vectors, SQLite FTS5 for keyword search.

Storage (index, db, config, logs) lives in BRAIN_HOME (default ~/.brain),
fully decoupled from the notes folder it indexes.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

# --------------------------------------------------------------------------- #
# Paths — decoupled from the notes folder (open-source change).
# --------------------------------------------------------------------------- #
BRAIN_HOME = Path(os.environ.get("BRAIN_HOME", Path.home() / ".brain"))
CHROMA_DIR = BRAIN_HOME / "chroma"
DB_PATH = BRAIN_HOME / "meta.sqlite"
LOG_PATH = BRAIN_HOME / "server.log"
CONFIG = BRAIN_HOME / "config.json"
BRAIN_HOME.mkdir(parents=True, exist_ok=True)

# --------------------------------------------------------------------------- #
# Constants — do not change (decisions already made).
# --------------------------------------------------------------------------- #
# Keep the embedding model resident so cold-start reloads (10-30s) never stall
# an MCP call. Belt-and-suspenders to the explicit keep_alive=-1 on every embed.
os.environ.setdefault("OLLAMA_KEEP_ALIVE", "-1")

OLLAMA_URL = "http://localhost:11434"
EMBED_MODEL = "nomic-embed-text"
CHUNK_CHARS = 1600
OVERLAP_CHARS = 200
EMBED_BATCH = 32
SKIP_DIRS = {".brain", ".obsidian", "__MACOSX", ".git"}

# --------------------------------------------------------------------------- #
# Logging — stderr only (stdout is the MCP transport).
# --------------------------------------------------------------------------- #
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(sys.stderr),
    ],
)
log = logging.getLogger("brain")


# --------------------------------------------------------------------------- #
# Obsidian auto-detect.
# --------------------------------------------------------------------------- #
def _obsidian_json_path() -> Optional[Path]:
    if sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "obsidian" / "obsidian.json"
    elif sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "obsidian" / "obsidian.json"
    else:
        return Path.home() / ".config" / "obsidian" / "obsidian.json"
    return None


def detect_obsidian_vaults() -> list[str]:
    """Return existing Obsidian vault paths, best candidate first."""
    found: list[tuple[float, bool, str]] = []
    oj = _obsidian_json_path()
    if oj and oj.exists():
        try:
            data = json.loads(oj.read_text(encoding="utf-8"))
            for _vid, info in (data.get("vaults") or {}).items():
                p = info.get("path")
                if p and Path(p).is_dir():
                    found.append(
                        (float(info.get("ts", 0)), bool(info.get("open", False)), p)
                    )
        except Exception as e:  # noqa: BLE001
            log.warning("Failed reading obsidian.json: %s", e)

    if found:
        # Prefer open=True, then most recent ts.
        found.sort(key=lambda t: (t[1], t[0]), reverse=True)
        return [p for _ts, _open, p in found]

    # Fallback: shallow walk of likely roots for a .obsidian/ subfolder.
    roots = [Path.home(), Path.home() / "Documents"]
    results: list[str] = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for child in root.iterdir():
                if child.is_dir() and (child / ".obsidian").is_dir():
                    results.append(str(child))
        except (PermissionError, OSError):
            continue
    return results


# --------------------------------------------------------------------------- #
# Vault resolution order: BRAIN_VAULT -> config.json -> auto-detect -> error.
# --------------------------------------------------------------------------- #
def resolve_vault() -> Path:
    if os.environ.get("BRAIN_VAULT"):
        return Path(os.environ["BRAIN_VAULT"])
    if CONFIG.exists():
        try:
            v = json.loads(CONFIG.read_text(encoding="utf-8")).get("vault")
            if v:
                return Path(v)
        except Exception as e:  # noqa: BLE001
            log.warning("Failed reading config.json: %s", e)
    vaults = detect_obsidian_vaults()
    if len(vaults) == 1:
        return Path(vaults[0])
    raise SystemExit("No vault configured. Run: brain setup")


# --------------------------------------------------------------------------- #
# Lazy backends (import only when needed so `detect`/`config` stay light).
# --------------------------------------------------------------------------- #
_collection = None
_chroma_client = None


def get_collection():
    global _collection, _chroma_client
    if _collection is None:
        import chromadb

        CHROMA_DIR.mkdir(parents=True, exist_ok=True)
        _chroma_client = chromadb.PersistentClient(path=str(CHROMA_DIR))
        _collection = _chroma_client.get_or_create_collection(
            "vault", metadata={"hnsw:space": "cosine"}
        )
    return _collection


def get_conn():
    import sqlite3

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS chunks(
               id TEXT PRIMARY KEY, path TEXT, heading TEXT,
               content TEXT, hash TEXT, indexed_at REAL)"""
    )
    conn.execute(
        """CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
               id UNINDEXED, path, heading, content,
               tokenize='porter unicode61')"""
    )
    conn.execute(
        """CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
               INSERT INTO chunks_fts(id, path, heading, content)
               VALUES (new.id, new.path, new.heading, new.content);
           END"""
    )
    conn.execute(
        """CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
               DELETE FROM chunks_fts WHERE id = old.id;
           END"""
    )
    conn.commit()
    return conn


def ollama_embed(texts: list[str]) -> list[list[float]]:
    import ollama

    out: list[list[float]] = []
    for i in range(0, len(texts), EMBED_BATCH):
        batch = texts[i : i + EMBED_BATCH]
        resp = ollama.embed(model=EMBED_MODEL, input=batch, keep_alive=-1)
        out.extend(resp.embeddings)
    return out


# --------------------------------------------------------------------------- #
# Chunking.
# --------------------------------------------------------------------------- #
def extract_frontmatter(text: str) -> tuple[str, str]:
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            nl = text.find("\n", end + 1)
            fm = text[: nl if nl != -1 else len(text)]
            body = text[nl + 1 :] if nl != -1 else ""
            return fm, body
    return "", text


_HEADING_RE = re.compile(r"^#{1,2}\s", re.M)


def chunk_file(path: Path, vault: Path) -> list[dict]:
    raw_text = path.read_text(encoding="utf-8", errors="replace")
    rel = path.relative_to(vault).as_posix()
    fm, body = extract_frontmatter(raw_text)

    # Split body into (heading, content) sections at ^#{1,2}\s lines.
    sections: list[tuple[str, str]] = []
    lines = body.splitlines(keepends=True)
    cur_heading = ""
    cur: list[str] = []
    for line in lines:
        if re.match(r"^#{1,2}\s", line):
            if cur or cur_heading:
                sections.append((cur_heading, "".join(cur)))
            cur_heading = line.lstrip("#").strip()
            cur = []
        else:
            cur.append(line)
    if cur or cur_heading:
        sections.append((cur_heading, "".join(cur)))
    if not sections:
        sections = [("", body)]

    chunks: list[dict] = []
    for heading, content in sections:
        prefix = ""
        if fm:
            prefix += fm + "\n"
        if heading:
            prefix += "# " + heading + "\n"

        def _mk(text_body: str, part: Optional[int]) -> None:
            raw = prefix + text_body
            if not raw.strip():
                return
            h = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
            pid = f"::p{part}" if part is not None else ""
            cid = f"{rel}::{heading or 'root'}{pid}::{h}"
            chunks.append(
                {"id": cid, "path": rel, "heading": heading, "content": raw, "hash": h}
            )

        if len(prefix) + len(content) <= CHUNK_CHARS:
            _mk(content, None)
        else:
            window = CHUNK_CHARS - len(prefix)
            step = window - OVERLAP_CHARS
            if step <= 0:
                _mk(content, 0)
                continue
            part = 0
            pos = 0
            while pos < len(content):
                _mk(content[pos : pos + window], part)
                part += 1
                pos += step
    return chunks


# --------------------------------------------------------------------------- #
# Indexing.
# --------------------------------------------------------------------------- #
def _skipped(path: Path, vault: Path) -> bool:
    try:
        rel_parts = path.relative_to(vault).parts
    except ValueError:
        return True
    for part in rel_parts[:-1]:
        if part in SKIP_DIRS or part.startswith("."):
            return True
    return not path.name.endswith(".md")


def index_file(path: Path, conn, col, vault: Path) -> int:
    chunks = chunk_file(path, vault)
    rel = path.relative_to(vault).as_posix()
    cur = conn.execute("SELECT id, hash FROM chunks WHERE path=?", (rel,))
    stored = {r[0]: r[1] for r in cur.fetchall()}

    current_ids = {c["id"] for c in chunks}
    new = [c for c in chunks if stored.get(c["id"]) != c["hash"]]
    stale = set(stored) - current_ids

    if stale:
        conn.executemany(
            "DELETE FROM chunks WHERE id=?", [(i,) for i in stale]
        )
        try:
            col.delete(ids=list(stale))
        except Exception as e:  # noqa: BLE001
            log.warning("Chroma delete failed: %s", e)

    if not new:
        conn.commit()
        return 0

    embeddings = ollama_embed([c["content"] for c in new])
    col.upsert(
        ids=[c["id"] for c in new],
        documents=[c["content"] for c in new],
        embeddings=embeddings,
        metadatas=[{"path": c["path"], "heading": c["heading"]} for c in new],
    )
    now = time.time()
    conn.executemany("DELETE FROM chunks WHERE id=?", [(c["id"],) for c in new])
    conn.executemany(
        "INSERT INTO chunks(id,path,heading,content,hash,indexed_at) "
        "VALUES (?,?,?,?,?,?)",
        [
            (c["id"], c["path"], c["heading"], c["content"], c["hash"], now)
            for c in new
        ],
    )
    conn.commit()
    return len(new)


def reindex_all() -> dict:
    vault = resolve_vault()
    conn = get_conn()
    col = get_collection()
    t0 = time.time()
    files = 0
    updated = 0
    seen: set[str] = set()
    for p in vault.rglob("*.md"):
        if _skipped(p, vault):
            continue
        files += 1
        seen.add(p.relative_to(vault).as_posix())
        try:
            updated += index_file(p, conn, col, vault)
        except Exception as e:  # noqa: BLE001
            log.error("Failed indexing %s: %s", p, e)

    # Orphan cleanup: paths in DB no longer on disk.
    cur = conn.execute("SELECT DISTINCT path FROM chunks")
    for (dbpath,) in cur.fetchall():
        if dbpath not in seen:
            rows = conn.execute(
                "SELECT id FROM chunks WHERE path=?", (dbpath,)
            ).fetchall()
            ids = [r[0] for r in rows]
            conn.executemany("DELETE FROM chunks WHERE id=?", [(i,) for i in ids])
            try:
                col.delete(ids=ids)
            except Exception as e:  # noqa: BLE001
                log.warning("Chroma orphan delete failed: %s", e)
    conn.commit()
    conn.close()
    return {
        "files": files,
        "chunks_updated": updated,
        "elapsed_s": round(time.time() - t0, 2),
    }


def reindex_one(rel: str) -> int:
    vault = resolve_vault()
    p = vault / rel
    if not p.exists():
        return 0
    conn = get_conn()
    col = get_collection()
    n = index_file(p, conn, col, vault)
    conn.close()
    return n


# --------------------------------------------------------------------------- #
# Search.
# --------------------------------------------------------------------------- #
def semantic_search(query: str, top_k: int = 5) -> list[dict]:
    col = get_collection()
    count = col.count() or 1
    emb = ollama_embed([query])[0]
    res = col.query(query_embeddings=[emb], n_results=min(top_k, count))
    out: list[dict] = []
    ids = res.get("ids", [[]])[0]
    docs = res.get("documents", [[]])[0]
    metas = res.get("metadatas", [[]])[0]
    dists = res.get("distances", [[]])[0]
    for i, cid in enumerate(ids):
        meta = metas[i] or {}
        out.append(
            {
                "id": cid,
                "path": meta.get("path", ""),
                "heading": meta.get("heading", ""),
                "content": (docs[i] or "")[:500],
                "score": round(1 - dists[i], 4),
            }
        )
    return out


def keyword_search(query: str, top_k: int = 10) -> list[dict]:
    conn = get_conn()
    q = re.sub(r"\W+", " ", query).strip()
    out: list[dict] = []
    if q:
        try:
            cur = conn.execute(
                "SELECT id, path, heading, content, rank FROM chunks_fts "
                "WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?",
                (q, top_k),
            )
            for cid, path, heading, content, rank in cur.fetchall():
                out.append(
                    {
                        "id": cid,
                        "path": path,
                        "heading": heading,
                        "content": (content or "")[:500],
                        "rank": rank,
                    }
                )
        except Exception as e:  # noqa: BLE001
            log.warning("FTS query failed: %s", e)
    conn.close()
    return out


def rrfusion(sem: list[dict], kw: list[dict], k: int = 60, top_k: int = 5) -> list[dict]:
    score: dict[str, float] = {}
    docs: dict[str, dict] = {}
    for rank, d in enumerate(sem):
        if "error" in (d.get("content", "").lower()):
            continue
        score[d["id"]] = score.get(d["id"], 0) + 1 / (k + rank + 1)
        docs[d["id"]] = d
    for rank, d in enumerate(kw):
        score[d["id"]] = score.get(d["id"], 0) + 1 / (k + rank + 1)
        docs.setdefault(d["id"], d)
    ranked = sorted(score.items(), key=lambda kv: kv[1], reverse=True)[:top_k]
    result = []
    for cid, s in ranked:
        d = dict(docs[cid])
        d["rrf_score"] = round(s, 6)
        result.append(d)
    return result


def hybrid_search(query: str, top_k: int = 5) -> list[dict]:
    sem = semantic_search(query, 20)
    kw = keyword_search(query, 20)
    return rrfusion(sem, kw, top_k=top_k)


# --------------------------------------------------------------------------- #
# Background indexing.
# --------------------------------------------------------------------------- #
_indexing_lock = threading.Lock()
_indexing_in_progress: set[str] = set()


def _reindex_background(rel: str, max_retries: int = 5) -> None:
    with _indexing_lock:
        if rel in _indexing_in_progress:
            return
        _indexing_in_progress.add(rel)
    try:
        delay = 2
        for attempt in range(max_retries):
            try:
                n = reindex_one(rel)
                log.info("Background reindex %s: %d chunks", rel, n)
                return
            except Exception as e:  # noqa: BLE001
                log.warning(
                    "Background reindex %s failed (attempt %d): %s",
                    rel,
                    attempt + 1,
                    e,
                )
                time.sleep(delay)
                delay = min(delay * 2, 30)
    finally:
        with _indexing_lock:
            _indexing_in_progress.discard(rel)


def _startup_reindex_scan() -> None:
    def _run() -> None:
        try:
            vault = resolve_vault()
            conn = get_conn()
            stale: list[str] = []
            for p in vault.rglob("*.md"):
                if _skipped(p, vault):
                    continue
                rel = p.relative_to(vault).as_posix()
                row = conn.execute(
                    "SELECT MAX(indexed_at) FROM chunks WHERE path=?", (rel,)
                ).fetchone()
                last = row[0] if row else None
                if last is None or p.stat().st_mtime > last:
                    stale.append(rel)
            conn.close()
            log.info("Startup scan: %d file(s) need reindex", len(stale))
            for rel in stale:
                _reindex_background(rel)
        except Exception as e:  # noqa: BLE001
            log.error("Startup scan failed: %s", e)

    threading.Thread(target=_run, daemon=True).start()


# --------------------------------------------------------------------------- #
# Note I/O.
# --------------------------------------------------------------------------- #
def read_note(rel: str) -> dict:
    vault = resolve_vault()
    p = vault / rel
    if not p.exists():
        return {"error": f"Not found: {rel}"}
    return {"path": rel, "content": p.read_text(encoding="utf-8", errors="replace")}


def list_recent(days: int = 7) -> list[dict]:
    vault = resolve_vault()
    cutoff = time.time() - days * 86400
    items = []
    for p in vault.rglob("*.md"):
        if _skipped(p, vault):
            continue
        m = p.stat().st_mtime
        if m >= cutoff:
            items.append(
                {
                    "path": p.relative_to(vault).as_posix(),
                    "modified": datetime.fromtimestamp(m).isoformat(),
                    "_m": m,
                }
            )
    items.sort(key=lambda d: d["_m"], reverse=True)
    for d in items:
        d.pop("_m")
    return items


def append_to_note(rel: str, content: str) -> dict:
    vault = resolve_vault()
    p = vault / rel
    if not p.exists():
        return {"error": f"Not found: {rel}"}
    with p.open("a", encoding="utf-8") as f:
        f.write("\n" + content)
    threading.Thread(target=_reindex_background, args=(rel,), daemon=True).start()
    return {"ok": True, "path": rel}


def create_note(rel: str, content: str) -> dict:
    vault = resolve_vault()
    p = vault / rel
    if p.exists():
        return {"error": f"Already exists: {rel}"}
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    threading.Thread(target=_reindex_background, args=(rel,), daemon=True).start()
    return {"ok": True, "path": rel}


def _slug(title: str) -> str:
    s = re.sub(r"\W+", " ", title.lower()).strip()
    return re.sub(r"\s+", "-", s)[:50]


def save_conversation(title: str, gist: str) -> dict:
    date = datetime.now().strftime("%Y-%m-%d")
    rel = f"06 Conversations/(C) {date}-{_slug(title)}.md"
    body = (
        f"---\ntitle: {title}\ndate: {date}\n---\n\n# {title}\n\n{gist}\n"
    )
    return create_note(rel, body)


def ingest_file(source: str) -> dict:
    date = datetime.now().strftime("%Y-%m-%d")
    if source.startswith(("http://", "https://")):
        import trafilatura

        downloaded = trafilatura.fetch_url(source)
        if not downloaded:
            return {"error": f"Could not fetch: {source}"}
        md = trafilatura.extract(downloaded, output_format="markdown") or ""
        title = source
    elif source.lower().endswith(".pdf"):
        import pymupdf4llm

        md = pymupdf4llm.to_markdown(source)
        title = Path(source).stem
    else:
        from markitdown import MarkItDown

        md = MarkItDown().convert(source).text_content
        title = Path(source).stem
    rel = f"00 Notes/References/(C) {date}-{_slug(title)}.md"
    body = f"---\nsource: {source}\ndate: {date}\n---\n\n# {title}\n\n{md}\n"
    return create_note(rel, body)


def get_status() -> dict:
    vault = resolve_vault()
    conn = get_conn()
    files = conn.execute("SELECT COUNT(DISTINCT path) FROM chunks").fetchone()[0]
    chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    conn.close()
    try:
        vectors = get_collection().count()
    except Exception:  # noqa: BLE001
        vectors = -1
    return {
        "vault": str(vault),
        "indexed_files": files,
        "indexed_chunks": chunks,
        "chroma_vectors": vectors,
    }


# --------------------------------------------------------------------------- #
# MCP server.
# --------------------------------------------------------------------------- #
def build_mcp():
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("brain")

    @mcp.tool()
    def hybrid_search_tool(query: str, top_k: int = 5) -> str:
        return json.dumps(hybrid_search(query, top_k))

    @mcp.tool()
    def semantic_search_tool(query: str, top_k: int = 5) -> str:
        return json.dumps(semantic_search(query, top_k))

    @mcp.tool()
    def keyword_search_tool(query: str, top_k: int = 10) -> str:
        return json.dumps(keyword_search(query, top_k))

    @mcp.tool()
    def read_note_tool(path: str) -> str:
        return json.dumps(read_note(path))

    @mcp.tool()
    def list_recent_tool(days: int = 7) -> str:
        return json.dumps(list_recent(days))

    @mcp.tool()
    def append_to_note_tool(path: str, content: str) -> str:
        return json.dumps(append_to_note(path, content))

    @mcp.tool()
    def create_note_tool(path: str, content: str) -> str:
        return json.dumps(create_note(path, content))

    @mcp.tool()
    def save_conversation_tool(title: str, gist: str) -> str:
        return json.dumps(save_conversation(title, gist))

    @mcp.tool()
    def ingest_file_tool(source: str) -> str:
        return json.dumps(ingest_file(source))

    @mcp.tool()
    def reindex_tool(path: Optional[str] = None) -> str:
        if path:
            return json.dumps({"chunks_updated": reindex_one(path), "path": path})
        return json.dumps(reindex_all())

    return mcp


def serve() -> None:
    vault = resolve_vault()
    log.info("brain-mcp serving vault: %s", vault)
    _startup_reindex_scan()
    mcp = build_mcp()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    serve()
