"""Project-local snapshots are authoritative. SQLite holds disposable indexes and cache."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from uuid import uuid4

from vestigare.documents.encoding import digest, encode
from vestigare.documents.paths import safe
from vestigare.requests.storage import read_json, request_lock, write_json

RUN_ID = re.compile(r"research_[0-9a-f]{16}")
FILES = frozenset(
    """
summary.md research_plan.json papers.json references.bib evidence.jsonl measurements.csv
citation_graph.json coverage.json disagreements.md research_gaps.md decisions.jsonl
result.json sources.json
""".split()
)


def atomic(path: Path, data: bytes) -> None:
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def migrate(db: sqlite3.Connection) -> None:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > 1:
        raise RuntimeError("Project requires a newer Vestigare")
    if version == 0:
        db.executescript("""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY, created REAL, data BLOB);
        CREATE TABLE IF NOT EXISTS edges(run TEXT, src TEXT, rel TEXT, dst TEXT, data TEXT);
        CREATE INDEX IF NOT EXISTS outgoing ON edges(src,rel);
        CREATE INDEX IF NOT EXISTS incoming ON edges(dst,rel);
        CREATE INDEX IF NOT EXISTS by_run ON edges(run);
        CREATE TABLE IF NOT EXISTS aliases(run TEXT, alias TEXT, paper TEXT);
        CREATE INDEX IF NOT EXISTS identity_lookup ON aliases(alias);
        CREATE VIRTUAL TABLE IF NOT EXISTS papers USING fts5(run UNINDEXED, id UNINDEXED, title, body);
        PRAGMA user_version=1;
        COMMIT;
        """)


class Project:
    def __init__(self, root: str | Path = ".") -> None:
        self.root = Path(root).resolve()
        self.literature = safe(self.root / "literature")
        legacy = safe(self.root / ".vestigare")
        # Existing projects keep their owner, cache, annotations and interrupted runs.
        self.home = (
            legacy if safe(legacy / "project.json").is_file() else safe(self.literature / ".vestigare")
        )
        self.runs = safe(self.literature / "_reviews")
        self.library = safe(self.literature / "library")
        self.papers = safe(self.literature / "papers")
        self.passages = safe(self.literature / "passages")
        self.exports = safe(self.literature / "exports")
        self.config = safe(self.home / "project.json")
        self.index = safe(self.home / "indexes") / "research.db"

    def init(self) -> dict:
        self.literature.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        with request_lock(self.home):
            if not self.config.exists():
                write_json(self.config, {"version": 1, "owner": uuid4().hex, "watch": {}, "notes": []})
            state = read_json(self.config)
            if state.get("version") != 1 or not state.get("owner"):
                raise RuntimeError("Unrecognized project. Check project.json")
            for folder in (
                self.runs,
                self.library,
                self.papers,
                self.passages,
                self.exports,
                self.index.parent,
            ):
                safe(folder).mkdir(mode=0o700, exist_ok=True)
        return {"project": str(self.root), "version": 1}

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(safe(self.index), timeout=10)
        migrate(db)
        return db

    def path(self, run_id: str) -> Path:
        if not RUN_ID.fullmatch(run_id):
            raise ValueError("Invalid run ID")
        current = safe(safe(self.runs) / run_id)
        old = safe(safe(self.home / "runs") / run_id)
        return old if not current.exists() and old.exists() else current

    def manifest(self, run_id: str) -> dict:
        data = read_json(safe(self.path(run_id) / "manifest.json"))
        if (
            data.get("run_id") != run_id
            or data.get("owner") != read_json(self.config)["owner"]
            or data.get("schema_version") != "1.0"
        ):
            raise ValueError("Unknown run ownership or schema")
        return data

    def list_runs(self) -> list[dict]:
        rows = []
        names = {
            p.name
            for directory in (self.runs, safe(self.home / "runs"))
            if directory.is_dir()
            for p in directory.iterdir()
            if RUN_ID.fullmatch(p.name)
        }
        for name in names:
            try:
                info = self.manifest(name)
                rows.append({k: info[k] for k in ("run_id", "created_at", "status", "query")})
            except (ValueError, RuntimeError, KeyError):
                rows.append({"run_id": name, "created_at": "", "status": "unrecognized"})
        return sorted(rows, key=lambda row: row["created_at"], reverse=True)

    def read(self, run_id: str, name: str = "result.json") -> bytes:
        info = self.manifest(run_id)
        if name not in FILES or name not in info.get("files", {}):
            raise ValueError("No such artifact. Resume interrupted runs first")
        data = safe(self.path(run_id) / name).read_bytes()
        if digest(data) != info["files"][name]:
            raise RuntimeError(f"Checksum mismatch in {name}")
        return data

    def load(self, run_id: str) -> dict:
        return json.loads(self.read(run_id))

    def passage(self, key: str, rows: list | None = None) -> list | None:
        """Keep inspected Sciverse slices separate from disposable search caches."""
        if not re.fullmatch(r"[a-f0-9]{64}", key):
            raise ValueError("Invalid passage key")
        path = safe(safe(self.passages) / f"{key}.json")
        if path.exists():
            data = read_json(path)
            if data.get("sha256") != digest(encode([key, data.get("rows")])):
                raise ValueError("Passage checksum mismatch")
            return data["rows"]
        if rows:
            write_json(path, {"rows": rows, "sha256": digest(encode([key, rows]))})
        return rows

    def cached(self, key: str, ttl: int) -> list | None:
        with closing(self.connect()) as db, db:
            row = db.execute(
                "SELECT data FROM cache WHERE key=? AND created>?", (key, time.time() - ttl)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def cache(self, key: str, rows: list) -> None:
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?)", (key, time.time(), encode(rows)))

    @staticmethod
    def _forget(db: sqlite3.Connection, run_id: str) -> None:
        for table in ("papers", "edges", "aliases"):
            db.execute(f"DELETE FROM {table} WHERE run=?", (run_id,))  # nosec B608 - table is from a fixed tuple

    def index_result(self, result: dict) -> None:
        run = result["run_id"]
        with closing(self.connect()) as db, db:
            self._forget(db, run)
            db.executemany(
                "INSERT INTO edges VALUES (?,?,?,?,?)",
                ((run, e["source"], e["relation"], e["target"], json.dumps(e)) for e in result["graph"]),
            )
            for p in result["papers"]:
                db.executemany(
                    "INSERT INTO aliases VALUES (?,?,?)", ((run, a, p["id"]) for a in p["identifiers"])
                )
                body = " ".join(x["text"] for x in result["evidence"] if x["paper"] == p["id"])
                db.execute(
                    "INSERT INTO papers VALUES (?,?,?,?)",
                    (run, p["id"], p["title"], f"{p.get('abstract') or ''} {body}"),
                )

    def rebuild(self) -> dict:
        with request_lock(self.home):
            completed = [r for r in self.list_runs() if r["status"] in {"completed", "partial"}]
            # Build beside the active file. Keep the old index on failure.
            previous = self.index
            self.index = previous.with_name(f"{uuid4().hex}.db")
            try:
                self.connect().close()
                for row in completed:
                    self.index_result(self.load(row["run_id"]))
                os.replace(self.index, safe(previous))
            finally:
                self.index.unlink(missing_ok=True)
                self.index = previous
        return {"indexed_runs": len(completed)}

    def delete(self, run_id: str, apply: bool = False) -> dict:
        with request_lock(self.home):
            info = self.manifest(run_id)
            folder = self.path(run_id)
            if info["status"] == "running":
                raise ValueError("Resume the interrupted run before deleting it")
            files = sorted(info["files"])
            for name in files:
                self.read(run_id, name)
            files.append("manifest.json")
            retained = sorted(p.name for p in folder.iterdir() if p.name not in files)
            if apply:
                with closing(self.connect()) as db, db:
                    self._forget(db, run_id)
                    for key in info.get("cache", []):
                        db.execute("DELETE FROM cache WHERE key=?", (key,))
                config = read_json(self.config)
                config["notes"] = [n for n in config["notes"] if n["run_id"] != run_id]
                for entry in config["watch"].values():
                    entry["runs"] = [r for r in entry["runs"] if r != run_id]
                write_json(self.config, config)
                for name in files:
                    (folder / name).unlink()
                if not retained:
                    folder.rmdir()
            return {"run_id": run_id, "deleted": apply, "files": files, "preserved": retained}

    def graph(self, action: str, identifier: str, other: str | None = None) -> dict:
        from vestigare.investigations.identity import canonical

        with closing(self.connect()) as db, db:
            if action == "search":
                phrase = '"' + identifier.replace('"', '""') + '"'
                rows = db.execute(
                    "SELECT run,id,title FROM papers WHERE papers MATCH ? ORDER BY rank LIMIT 100", (phrase,)
                )
                return {"matches": [dict(zip(("run_id", "id", "title"), r, strict=True)) for r in rows]}

            def aliases(value: str) -> set[str]:
                key = canonical(value)
                ids = db.execute(
                    """SELECT DISTINCT b.alias FROM aliases a JOIN aliases b
                                 ON a.run=b.run AND a.paper=b.paper WHERE a.alias=?""",
                    (key,),
                )
                return {key, *(row[0] for row in ids)}

            def links(keys: set[str], mode: str) -> list[dict]:
                out = []
                for key in sorted(keys):
                    for run, raw in db.execute("SELECT run,data FROM edges WHERE src=? OR dst=?", (key, key)):
                        e = json.loads(raw)
                        if mode == "references" and (e["source"] != key or e["relation"] != "cites"):
                            continue
                        if mode == "citations" and (e["target"] != key or e["relation"] != "cites"):
                            continue
                        if mode == "lineage" and e["relation"] not in (
                            "has_version",
                            "corrects",
                            "supersedes",
                        ):
                            continue
                        out.append({"run_id": run, **e})
                return out

            if action == "shared-references":
                if not other:
                    raise ValueError("Two papers required")
                left, right = (links(aliases(v), "references") for v in (identifier, other))
                shared = {e["target"] for e in left} & {e["target"] for e in right}
                return {"shared": sorted(shared), "edges": [e for e in left + right if e["target"] in shared]}
            if action not in ("related", "references", "citations", "lineage"):
                raise ValueError("Unknown graph operation")
            keys = aliases(identifier)
            edges = links(keys, action)
            if action == "lineage":
                while new := {e[k] for e in edges for k in ("source", "target")} - keys:
                    keys.update(new)
                    edges.extend(links(new, action))
            return {"edges": list({encode(e): e for e in edges}.values())}
