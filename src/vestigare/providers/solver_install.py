"""Install the pinned upstream FlareSolverr bundle in per-user storage."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
from pathlib import Path, PurePosixPath
import platform
import stat
import tarfile
from tempfile import TemporaryDirectory
import time
from typing import BinaryIO
from urllib.parse import urlsplit
import zipfile

import requests

from vestigare import config
from vestigare.documents.paths import safe
from vestigare.documents.storage import LiteratureRequestBusy, read_json, request_lock, write_json

logger = logging.getLogger(__name__)
VERSION = "3.5.2"
BASE = f"https://github.com/FlareSolverr/FlareSolverr/releases/download/v{VERSION}"
BLOCK = 1024 * 1024


@dataclass(frozen=True)
class Release:
    asset: str
    executable: str
    size: int
    sha256: str

    @property
    def directory(self) -> Path:
        target = safe(config.CONFIG_DIR)
        for component in ("tools", "flaresolverr", VERSION + "-" + self.sha256[:12]):
            target = safe(target / component)
        return target


# Digest and size from GitHub's release metadata. Update both when updating VERSION.
RELEASES = {
    "Linux": Release(
        "flaresolverr_linux_x64.tar.gz",
        "flaresolverr",
        262840948,
        "84f6df48849b2e1742692841805c4f284118fe4e2798b49d3a78159e89a46a91",
    ),
    "Windows": Release(
        "flaresolverr_windows_x64.zip",
        "flaresolverr.exe",
        378135875,
        "309abd7c821546325ae6c509b40d969c5e39034be2314d21b3f5e0517feda7a7",
    ),
}


def release() -> Release | None:
    if platform.machine().lower() in {"amd64", "x86_64"}:
        return RELEASES.get(platform.system())
    return None


def installed() -> bool:
    """Offline presence check. Full bundle verification happens before execution."""
    item = release()
    return bool(
        item
        and safe(item.directory / "receipt.json").is_file()
        and safe(item.directory / item.executable).is_file()
    )


def _download(item: Release, path: Path, deadline: float) -> None:
    url = BASE + "/" + item.asset
    digest = hashlib.sha256()
    remaining = item.size
    with requests.Session() as session:
        session.trust_env = False
        for _ in range(3):
            target = urlsplit(url)
            if target.scheme != "https" or target.netloc not in {
                "github.com",
                "release-assets.githubusercontent.com",
                "objects.githubusercontent.com",
            }:
                raise ValueError("Unexpected FlareSolverr download host")
            if time.monotonic() >= deadline:
                raise ValueError("FlareSolverr download timed out")
            timeout = min(60, max(0.01, deadline - time.monotonic()))
            with session.get(url, stream=True, allow_redirects=False, timeout=timeout) as response:
                if response.is_redirect:
                    url = response.headers["Location"]
                    continue
                if response.status_code != 200:
                    raise ValueError(f"FlareSolverr download failed with HTTP {response.status_code}")
                with path.open("xb") as output:
                    for block in response.iter_content(BLOCK):
                        remaining -= len(block)
                        if remaining < 0 or time.monotonic() >= deadline:
                            raise ValueError("FlareSolverr download exceeded the size or time limit")
                        digest.update(block)
                        output.write(block)
                break
    if remaining != 0 or digest.hexdigest() != item.sha256:
        raise ValueError("FlareSolverr release size or SHA-256 mismatch")


def _unpack(path: Path, dest: Path, item: Release) -> None:
    files = {}
    remaining = 1_800_000_000

    def copy(name: str, size: int, mode: int, stream: BinaryIO) -> None:
        nonlocal remaining
        parts = PurePosixPath(name).parts
        if (
            len(parts) < 2
            or parts[0] != "flaresolverr"
            or "\\" in name
            or ":" in name
            or any(p == ".." or p.endswith((" ", ".")) for p in parts)
        ):
            raise ValueError("Invalid runtime file path")
        remaining -= size
        if size < 0 or remaining < 0 or len(files) >= 5000:
            raise ValueError("Unexpected FlareSolverr archive size")
        target = dest.joinpath(*parts[1:])
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        with target.open("xb") as out:
            while chunk := stream.read(BLOCK):
                size -= len(chunk)
                if size < 0:
                    raise ValueError("Runtime member exceeds declared size")
                digest.update(chunk)
                out.write(chunk)
        if size:
            raise ValueError("Truncated runtime member")
        target.chmod(0o700 if mode & 0o111 or target.name == item.executable else 0o600)
        files[target.relative_to(dest).as_posix()] = digest.hexdigest()

    if item.asset.endswith(".zip"):
        with zipfile.ZipFile(path) as bundle:
            for entry in bundle.infolist():
                mode = entry.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise ValueError("Unexpected link in runtime bundle")
                if not entry.is_dir():
                    with bundle.open(entry) as stream:
                        copy(entry.orig_filename, entry.file_size, mode, stream)
    else:
        with tarfile.open(path, mode="r|gz") as bundle:
            for member in bundle:
                if member.isdir():
                    continue
                if not member.isfile() or member.issparse():
                    raise ValueError("Unexpected runtime member")
                with bundle.extractfile(member) as stream:
                    copy(member.name, member.size, member.mode, stream)
    if item.executable not in files:
        raise ValueError("FlareSolverr executable missing from bundle")
    write_json(
        dest / "receipt.json", dict(version=VERSION, asset=item.asset, sha256=item.sha256, files=files)
    )


def verify(item: Release) -> Path:
    directory = item.directory
    receipt = read_json(safe(directory / "receipt.json"))
    files = receipt.get("files")
    if receipt.get("sha256") != item.sha256 or not isinstance(files, dict) or item.executable not in files:
        raise ValueError("Invalid FlareSolverr installation receipt")
    for name, expected in files.items():
        path = directory
        for part in PurePosixPath(name).parts:
            if part in ("/", "..") or "\\" in part or ":" in part:
                raise ValueError("Invalid runtime receipt path")
            path = safe(path / part)
        if not path.is_file():
            raise ValueError("Incomplete FlareSolverr installation")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise ValueError("Modified FlareSolverr installation")
    return directory / item.executable


def ensure(timeout: float = 240) -> Path:
    """Publish the complete directory atomically. Share the install across agents."""
    item = release()
    if not item:
        raise ValueError("Automatic FlareSolverr installation requires Linux x64 or Windows x64")
    folder = item.directory
    deadline = time.monotonic() + timeout
    try:
        if folder.exists():
            return verify(item)
        for parent in (config.CONFIG_DIR, folder.parent.parent, folder.parent):
            safe(parent).mkdir(mode=0o700, parents=True, exist_ok=True)
        safe(folder.parent / ".request.lock")
        while True:
            try:
                with request_lock(folder.parent):
                    if folder.exists():
                        return verify(item)
                    logger.info("Installing FlareSolverr %s (%d MB)", VERSION, item.size // 1_000_000)
                    with TemporaryDirectory(dir=folder.parent) as tmp:
                        path = Path(tmp) / item.asset
                        unpacked = Path(tmp) / "runtime"
                        unpacked.mkdir(mode=0o700)
                        _download(item, path, deadline)
                        _unpack(path, unpacked, item)
                        unpacked.rename(folder)
                    return folder / item.executable
            except LiteratureRequestBusy:
                if time.monotonic() >= deadline:
                    raise ValueError("Timed out waiting for FlareSolverr installation") from None
                time.sleep(0.25)
    except (OSError, requests.RequestException, RuntimeError, tarfile.TarError, zipfile.BadZipFile) as exc:
        raise ValueError(f"FlareSolverr installation failed ({type(exc).__name__})") from None


def dependencies() -> list[str]:
    """Report common missing runtime prerequisites without executing the bundle."""
    if platform.system() != "Linux":
        return []
    from ctypes.util import find_library
    from shutil import which

    missing = [] if which("Xvfb") else ["Xvfb"]
    if not find_library("asound"):
        missing.append("libasound.so.2")
    return missing
