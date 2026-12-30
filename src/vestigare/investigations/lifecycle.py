"""Installer-specific maintenance. Never remove research directories or credentials."""

from __future__ import annotations

from contextlib import closing
import importlib.metadata
import json
from pathlib import Path
import re
import sqlite3
import subprocess  # nosec B404 - package manager commands are fixed internal lists
import sys

from vestigare import __version__, config
from vestigare.documents.paths import safe
from vestigare.investigations.storage import Project
from vestigare.providers.research import readiness
from vestigare.providers import solver
from vestigare.requests.storage import read_json, request_lock, write_json

REPOSITORY = "https://github.com/shenfurkan/vestigare.git"
VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)+")


def installer() -> str:
    base = Path(sys.prefix)
    if (base / "uv-receipt.toml").is_file():
        return "uv"
    if (base / "pipx_metadata.json").is_file():
        return "pipx"
    try:
        data = importlib.metadata.distribution("vestigare").read_text("direct_url.json")
        if data and json.loads(data).get("dir_info", {}).get("editable"):
            return "source"
    except importlib.metadata.PackageNotFoundError:
        return "source"
    return "pip" if sys.prefix != sys.base_prefix else "system"


def status(project: Project) -> dict:
    home = config.CONFIG_DIR
    paths = {home, project.literature}
    if project.home.parent == project.root:
        paths.add(project.home)
    return dict(
        version=__version__,
        installer=installer(),
        python=sys.version.split()[0],
        configured=config.CONFIG_FILE.is_file(),
        local_flaresolverr=bool(solver.configured() or solver.service_url()),
        online=config.load_config().get("research_online") is True,
        project=str(project.root),
        initialized=project.config.is_file(),
        runs=len(project.list_runs()),
        providers=readiness(),
        storage_bytes={
            str(p): sum(f.stat().st_size for f in p.rglob("*") if f.is_file() and not f.is_symlink())
            for p in paths
            if p.is_dir()
        },
    )


def setup(
    online: bool | None = None,
    flaresolverr_bin: str | None = None,
    clear_flaresolverr: bool = False,
    use_local_service: bool = False,
) -> dict[str, object]:
    if flaresolverr_bin and clear_flaresolverr:
        raise ValueError("Choose a FlareSolverr binary or clear the saved path")
    binary = solver.executable(flaresolverr_bin) if flaresolverr_bin else None
    home = safe(config.CONFIG_DIR)
    home.mkdir(mode=0o700, exist_ok=True, parents=True)
    with request_lock(home):
        for name in ("cache", "logs", "indexes"):
            safe(home / name).mkdir(mode=0o700, exist_ok=True)
        path = safe(config.CONFIG_FILE)
        data = read_json(path) if path.exists() else {}
        if online is not None:
            data["research_online"] = online
        if binary or clear_flaresolverr:
            data.pop("flaresolverr_local", None)
        if binary:
            data["flaresolverr_bin"] = str(binary)
        if use_local_service:
            data["flaresolverr_local"] = True
        if clear_flaresolverr or use_local_service:
            data.pop("flaresolverr_bin", None)
        data.setdefault("research_online", False)
        write_json(path, data)
        with closing(sqlite3.connect(safe(home / "state.db"))) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] > 1:
                raise RuntimeError("Unsupported state version")
            db.executescript("""CREATE TABLE IF NOT EXISTS installs(
                id INTEGER PRIMARY KEY, previous TEXT, installer TEXT, operation TEXT);
                PRAGMA user_version=1;""")
        write_json(
            safe(home / "managed.json"),
            {
                "version": 1,
                "directories": ["cache", "logs", "indexes"],
                "preserve": ["credentials.json", "config.json", "state.db"],
            },
        )
    return {
        "configured": True,
        "online": data["research_online"],
        "home": str(home),
        "local_flaresolverr": bool(solver.configured() or solver.service_url()),
    }


def maintenance(project: Project, action: str, apply: bool = False) -> dict:
    if action == "clean":
        if not project.index.exists():
            return {"cache_entries": 0, "deleted": False}
        with request_lock(project.home), closing(project.connect()) as db, db:
            count = db.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
            if apply:
                db.execute("DELETE FROM cache")
        return {"cache_entries": count, "deleted": apply}
    if action == "repair":
        result = setup()
        if not project.config.exists():
            return result
    project.init()
    return project.rebuild()


def latest_version() -> str:
    try:
        tags = subprocess.run(
            ["git", "ls-remote", "--tags", "--refs", "--sort=-v:refname", REPOSITORY, "v*"],
            check=True, capture_output=True, text=True, timeout=12,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Cannot list Vestigare tags. Check Git and access to GitHub.") from exc
    for line in tags.splitlines():
        version = line.partition("\trefs/tags/v")[2]
        if VERSION.fullmatch(version):
            return version
    raise RuntimeError("No Vestigare version tags found on GitHub")


def previous_version(tool: str) -> str:
    path = safe(config.CONFIG_DIR / "state.db")
    if path.is_file():
        with closing(sqlite3.connect(path)) as db:
            record: tuple[object] | None = db.execute(
                "SELECT previous FROM installs WHERE installer=? ORDER BY id DESC LIMIT 1", (tool,)
            ).fetchone()
        if record and isinstance(record[0], str) and VERSION.fullmatch(record[0]):
            return record[0]
    raise ValueError("No installed version recorded")


def package(action: str, check: bool = False, apply: bool = False) -> dict[str, object]:
    tool = installer()
    if check:
        return {"installed": __version__, "latest": latest_version(), "installer": tool}
    if tool in {"source", "system"}:
        return {
            "status": "unsupported",
            "installer": tool,
            "code": "unmanaged_install",
            "recovery": "Use your checkout or system package manager. No files changed.",
        }
    if action == "uninstall":
        command = {
            "uv": ["uv", "tool", "uninstall", "vestigare"],
            "pipx": ["pipx", "uninstall", "vestigare"],
            "pip": [sys.executable, "-m", "pip", "uninstall", "--yes", "vestigare"],
        }[tool]
        if apply:
            _ = subprocess.run(command, check=True, stdout=sys.stderr)
    elif action in ("update", "rollback"):
        version = latest_version() if action == "update" else previous_version(tool)
        if action == "update" and tuple(map(int, version.split("."))) <= tuple(map(int, __version__.split("."))):
            return {"installer": tool, "installed": __version__, "latest": version, "applied": False}
        target = f"git+{REPOSITORY}@v{version}"
        command = {
            "uv": ["uv", "tool", "install", "--force", target],
            "pipx": ["pipx", "install", "--force", target],
            "pip": [sys.executable, "-m", "pip", "install", target],
        }[tool]
        if apply:
            _ = setup()
            home = config.CONFIG_DIR
            with request_lock(home), closing(sqlite3.connect(safe(home / "state.db"))) as db, db:
                _ = subprocess.run(command, check=True, stdout=sys.stderr)
                _ = db.execute(
                    "INSERT INTO installs(previous,installer,operation) VALUES (?,?,?)",
                    (__version__, tool, action),
                )
    else:
        raise ValueError("Unknown package action")
    return {
        "installer": tool,
        "command": command,
        "applied": apply,
        "preserve": "All research and credentials",
    }
