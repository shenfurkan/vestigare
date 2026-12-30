"""Manage an operator-installed FlareSolverr executable for one Sci-Hub operation."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess  # nosec B404 - launches only the validated local FlareSolverr executable
import time
from urllib.parse import urlsplit

import requests

from vestigare.config import load_config
from vestigare.providers import solver_install

_local: ContextVar[str | None] = ContextVar("vestigare_local_solver", default=None)
LOOPBACK = "http://127.0.0.1:8191/v1"


def configured() -> str | None:
    return os.environ.get("FLARESOLVERR_BIN") or load_config().get("flaresolverr_bin")


def service_url() -> str | None:
    return os.environ.get("FLARESOLVERR_URL") or (
        LOOPBACK if load_config().get("flaresolverr_local") is True else None
    )


def find_binary() -> Path | None:
    """Check standard install locations without launching an unknown executable."""
    name = "flaresolverr.exe" if os.name == "nt" else "flaresolverr"
    found = shutil.which(name)
    candidates = [Path(found)] if found else []
    candidates += [
        Path.home() / ".local" / "bin" / name,
        Path.home() / "flaresolverr" / name,
        Path("/opt/flaresolverr") / name,
        Path("/usr/local/bin") / name,
    ]
    if os.name == "nt":
        candidates.extend(
            Path(os.environ[k]) / "FlareSolverr" / name
            for k in ("ProgramFiles", "LOCALAPPDATA")
            if os.environ.get(k)
        )
    for path in candidates:
        if path.is_absolute() and path.is_file() and os.access(path, os.X_OK):
            return path.resolve()
    return None


def loopback_running() -> bool:
    """Probe only the standard local port, with no credentials, forwarding or redirects."""
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.get(
                LOOPBACK.removesuffix("v1"), timeout=0.5, stream=True, allow_redirects=False
            ) as response:
                if response.status_code != 200:
                    return False
                data = json.loads(response.raw.read(4096))
                return isinstance(data, dict) and "flaresolverr" in str(data.get("msg", "")).lower()
    except (requests.RequestException, OSError, ValueError):
        return False


def executable(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("FlareSolverr needs an absolute path to a local executable")
    return path.resolve(strict=True)


def post(endpoint: str, **kwargs: object) -> requests.Response:
    """Keep locally managed browser requests off ambient proxies."""
    local = _local.get() or service_url()
    timeout = kwargs.pop("timeout", 60)
    if not local:
        return requests.post(endpoint, timeout=timeout, **kwargs)
    with requests.Session() as session:
        session.trust_env = False
        return session.post(local, allow_redirects=False, timeout=timeout, **kwargs)


def render(url: str, timeout: float, bound: int) -> bytes:
    """Render a landing page with the local binary, with a bounded response."""
    deadline = time.monotonic() + timeout
    with local_service(timeout) as endpoint:
        remaining = deadline - time.monotonic()
        if not endpoint or remaining <= 0:
            raise ValueError("Local browser unavailable or out of time")
        body = {"cmd": "request.get", "url": url, "maxTimeout": int(1000 * remaining)}
        with post(endpoint, json=body, stream=True, timeout=remaining) as response:
            if response.status_code != 200:
                raise ValueError("Local browser request failed")
            data = bytearray()
            for block in response.iter_content(65536):
                if len(data) + len(block) > min(bound, 5_000_000):
                    raise ValueError("Local browser response exceeds size limit")
                data.extend(block)
        result = json.loads(data)
        solution = result.get("solution") or {}
        target = urlsplit(solution.get("url") or "")
        if (
            result.get("status") != "ok"
            or solution.get("status") != 200
            or target.scheme != "https"
            or target.netloc != urlsplit(url).netloc
        ):
            raise ValueError("Local browser returned an unexpected page")
        return solution["response"].encode()


def _stop(child: subprocess.Popen) -> None:
    if child.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(child.pid, signal.SIGTERM)
        else:
            child.terminate()
        child.wait(timeout=3)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            os.killpg(child.pid, signal.SIGKILL)
        else:
            child.kill()
        child.wait()
    except ProcessLookupError:
        child.wait()


@contextmanager
def local_service(timeout: float = 30) -> Iterator[str | None]:
    """Start only an explicitly configured local binary. Never stop an external service."""
    value = configured()
    if not value or _local.get():
        yield _local.get() or service_url()
        return
    path = executable(value)
    item = solver_install.release()
    if item and Path(value) == item.directory / item.executable:
        path = solver_install.verify(item)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    # No API keys, project credentials or proxy configuration in the child environment.
    allowed = {
        "HOME",
        "USER",
        "LANG",
        "PATH",
        "TMPDIR",
        "TMP",
        "TEMP",
        "SYSTEMROOT",
        "WINDIR",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "DISPLAY",
        "XAUTHORITY",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    env.update(HOST="127.0.0.1", PORT=str(port), PROMETHEUS_ENABLED="false")
    deadline = time.monotonic() + min(30.0, timeout)
    try:
        child = subprocess.Popen(  # nosec B603 - executable and environment are validated above
            [str(path)],
            cwd=path.parent,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=os.name == "posix",
        )
    except OSError as exc:
        raise ValueError("Unable to launch FlareSolverr") from exc
    try:
        with requests.Session() as session:
            session.trust_env = False
            while child.poll() is None and time.monotonic() < deadline:
                try:
                    resp = session.get(base + "/", timeout=0.35, allow_redirects=False)
                    if resp.status_code == 200 and "flaresolverr" in resp.json().get("msg", "").lower():
                        break
                except (requests.RequestException, ValueError):
                    pass
                time.sleep(0.1)
            else:
                raise ValueError("Local FlareSolverr failed its startup check")
        token = _local.set(base + "/v1")
        try:
            yield _local.get()
        finally:
            _local.reset(token)
    finally:
        _stop(child)
