"""Real backends for generated sites: one container per site.

``maxwell/sites/backend.py`` gives a static page a place to keep things. This gives it a
server — the site writes actual Python, it runs as its own process, and it owns
its routes, its database, its secrets, and its outbound calls. New apps use
FastAPI/Uvicorn and SQLite; legacy Flask applications remain supported.

The shape:

* Code lives in ``DATA_DIR/site_servers/<slug>/`` — **outside** the web root, so
  the source and any secrets are never served as static files.
* Each site gets a container from the ``maxwell-site-runtime`` image: code
  read-only at ``/app``, a private writable ``/data`` for its database, no
  capabilities, runsc isolation, uid 10001, half a core, 256MiB without swap,
  and a port published on 127.0.0.1 only.
* Starts require the host-installed ``maxwell-sites.slice`` aggregate budget:
  2 CPUs, 4GiB RAM without swap, 2048 tasks and at most 64 managed containers.
* Requests reach it at ``/bot/<slug>/api/...``, which the API server proxies to
  that port (see ``site_proxy`` in api/api_server.py). Nothing else on the box
  can be reached through that path, and the container's port is not exposed
  publicly on its own.
* ``--restart unless-stopped`` means a reboot or a docker restart brings every
  site backend back without the bot having to do anything.

Secrets go in as environment variables and stay in the registry file, which
lives with the rest of the bot's data — never in the site directory, never in
a tool result, never in ``read``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import socket
import stat
import uuid
from pathlib import Path
from typing import Any

from maxwell.sites.routes import client_guide, route_mount_errors, server_path
from maxwell.process_utils import communicate_process
from utils import FileLock, FileLockTimeout, _atomic_json_write_sync, controller_id, docker_bind_path

logger = logging.getLogger(__name__)

IMAGE = "maxwell-site-runtime"
DOCKERFILE_DIR = str(Path(__file__).resolve().parents[2] / "docker" / "site-runtime")
# A second controller on the same Docker daemon (e.g. Dev) sets
# MAXWELL_CONTROLLER_ID so its backends never collide with Production's names,
# labels, admission slots, or cleanup.
CONTROLLER_ID = controller_id()
CONTAINER_PREFIX = "maxwell-site-" if not CONTROLLER_ID else f"maxwell-{CONTROLLER_ID}-site-"
# Deliberately NOT the same prefix as CONTAINER_PREFIX. When they matched, a
# per-site image and its container shared one identifier, and `docker inspect`
# went on finding the image after the container was removed — so the
# wait-for-removal loop span for its full timeout on every deploy.
IMAGE_PREFIX = "maxwell-siteimg-" if not CONTROLLER_ID else f"maxwell-{CONTROLLER_ID}-siteimg-"
CONTAINER_PORT = 8000


def _port_range() -> range:
    try:
        low = int(os.environ.get("MAXWELL_SITE_PORT_MIN", "8800"))
        high = int(os.environ.get("MAXWELL_SITE_PORT_MAX", "8900"))
    except ValueError:
        low, high = 8800, 8900
    if not (1024 < low < high <= 65536):
        low, high = 8800, 8900
    return range(low, high)


# Ports handed to site backends. Loopback only — the public path is the proxy.
PORT_RANGE = _port_range()

# Per-container limits. A site backend is a toy web service, not a workload.
MEMORY = "256m"
CPUS = "0.5"
PIDS = "128"


# Every managed backend (including stopped containers) consumes an admission slot.
MAX_BACKENDS = 64
POOL_SLICE = "maxwell-sites.slice"
POOL_MEMORY = 4 * 1024**3
POOL_TASKS = 2048
POOL_READY_DIR = Path("/run/maxwell-sites-policy")
POOL_CGROUP = Path("/run/maxwell-host-cgroup/maxwell.slice/maxwell-sites.slice")
POOL_READY_TOKEN = "maxwell-sites-resource-pool-v1"
SETUP_COMMAND = "sudo bash scripts/setup_site_host.sh"
MAX_CODE_BYTES = 400_000
MAX_FILES = 20
MAX_ENV_KEYS = 25
MAX_ENV_VALUE = 4_000
START_TIMEOUT = 25.0
# How long a crash-loop must last before we give up. RestartCount stays
# > 0 forever after a single restart, so treating it as fatal on the first
# inspect false-failed apps that came up healthy on the second try — and
# tore them down before docker flushed any logs.
CRASH_GRACE_SECONDS = 1.5
_LIFECYCLE_LOCK = asyncio.Lock()

ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
SLUG_RE = re.compile(r"^[a-z0-9-]{2,30}$")

# Names a backend must not receive: PATH/HOME shape the runtime, and PORT is
# ours to set.
RESERVED_ENV = {"PATH", "HOME", "PORT", "PYTHONPATH", "LD_PRELOAD", "LD_LIBRARY_PATH"}


class SiteServerError(Exception):
    """Something the model can fix by calling again differently."""


def _check_slug(slug: str) -> str:
    if not SLUG_RE.fullmatch(str(slug or "")):
        raise SiteServerError("bad site slug")
    return str(slug)



@contextlib.asynccontextmanager
async def site_mutation(data_dir, slug: str):
    """Hold one slug across authorization, filesystem changes and metadata.

    Share create_site's lock with the dashboard and other site tools so a
    delete/reclaim cannot hand an in-flight old owner's writes to a new owner.
    Backend start/stop/destroy use a separate daemon lifecycle lock.
    """
    slug = _check_slug(slug)
    lock = FileLock(Path(data_dir) / "site_locks" / f"{slug}.lock", timeout=0)
    deadline = asyncio.get_running_loop().time() + 15
    while True:
        try:
            lock.__enter__()
            break
        except FileLockTimeout:
            if asyncio.get_running_loop().time() >= deadline:
                raise SiteServerError("another update for this site is busy; retry") from None
            await asyncio.sleep(0.05)
    try:
        yield
    finally:
        lock.__exit__(None, None, None)

def container_name(slug: str) -> str:
    return CONTAINER_PREFIX + _check_slug(slug)


def code_dir(data_dir, slug: str) -> Path:
    return Path(data_dir) / "site_servers" / _check_slug(slug)


def state_dir(data_dir, slug: str) -> Path:
    """The container's writable /data — its database lives here."""
    return Path(data_dir) / "site_servers" / _check_slug(slug) / "_data"


SITE_UID = 10001
SITE_GID = 10001


def _site_access_mode(info: os.stat_result, *, directory: bool) -> int:
    """Least-permissive mode giving the site uid access to a controller-owned path.

    The backend runs as SITE_UID:SITE_GID and is neither the owner nor (usually)
    in the path's group, so it gets the "other" bits. Group bits are only
    granted when the group already IS the site's group; in that case POSIX
    checks the group bits instead of "other", so "other" gets nothing. The
    owner (the controller) keeps full access for later lifecycle operations.
    Directories keep the sticky bit so the site cannot delete controller files.
    """
    access = 0o7 if directory else 0o6
    if info.st_gid == SITE_GID:
        mode = (access << 6) | (access << 3)
    else:
        mode = (access << 6) | access
    return (stat.S_ISVTX | mode) if directory else mode


def prepare_state_dir(data_dir, slug: str) -> Path:
    """Preserve existing databases while allowing uid 10001 to write them.

    A cap-dropped controller cannot chown legacy root-owned SQLite files.
    In that case owner-controlled chmod is safe inside this site's private
    data mount. Never follow links or silently accept unreadable state.
    """
    path = state_dir(data_dir, slug)
    if path.is_symlink() or code_dir(data_dir, slug).is_symlink():
        raise SiteServerError("backend data directory must not be a symlink")
    try:
        path.mkdir(parents=True, exist_ok=True)
        def walk_error(exc):
            raise exc

        # Descriptor-relative traversal and O_NOFOLLOW matter while a live
        # backend can mutate /data. A link swapped after validation must never
        # cause chmod/chown to reach a host file outside this private mount.
        root_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for _root, dirs, files, directory_fd in os.fwalk(
                ".", dir_fd=root_fd, follow_symlinks=False, onerror=walk_error
            ):
                info = os.fstat(directory_fd)
                if info.st_uid != SITE_UID or info.st_mode & 0o700 != 0o700:
                    # Keep controller-owned directories controller-owned, so
                    # cap_drop=ALL does not block its next lifecycle operation.
                    os.fchmod(directory_fd, _site_access_mode(info, directory=True))
                for name in dirs + files:
                    info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                        raise SiteServerError(f"unsupported file in backend data: {name}")
                # A directory the site created for itself with 0700 is not
                # traversable by a cap-dropped controller. The site already
                # has the access it needs, so do not descend (fwalk would open
                # it before we could skip it and fail every later deploy).
                for name in list(dirs):
                    info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if info.st_uid == SITE_UID and info.st_mode & 0o005 != 0o005:
                        dirs.remove(name)
                for name in files:
                    info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if info.st_uid == SITE_UID and info.st_mode & 0o600 == 0o600:
                        continue
                    fd = os.open(
                        name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=directory_fd,
                    )
                    try:
                        if not stat.S_ISREG(os.fstat(fd).st_mode):
                            raise SiteServerError(f"unsupported file in backend data: {name}")
                        # Set mode while the controller still owns the file.
                        os.fchmod(fd, 0o660)
                        try:
                            os.fchown(fd, SITE_UID, SITE_GID)
                        except PermissionError:
                            # SQLite must be able to update old root-owned
                            # databases and WAL/journal files, not just /data.
                            os.fchmod(fd, _site_access_mode(os.fstat(fd), directory=False))
                    finally:
                        os.close(fd)
        finally:
            os.close(root_fd)
    except OSError as exc:
        raise SiteServerError(
            f"cannot prepare persistent backend data without losing files: {exc}. "
            "On the Docker host, grant uid 10001 read/write access to this site's "
            "_data directory and its existing database files, then retry."
        ) from exc
    return path


def registry_path(data_dir) -> Path:
    return Path(data_dir) / "site_servers.json"


# ── registry ──────────────────────────────────────────────────────────────
def _read_registry(data_dir, *, for_write: bool = False) -> dict[str, dict]:
    try:
        raw = json.loads(registry_path(data_dir).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, OSError, UnicodeError, ValueError) as exc:
        if for_write:
            raise SiteServerError("refusing to overwrite unreadable site registry") from exc
        return {}
    if for_write and (
        not isinstance(raw, dict)
        or any(not SLUG_RE.fullmatch(str(k)) or not isinstance(v, dict) for k, v in raw.items())
    ):
        raise SiteServerError("refusing to overwrite malformed site registry")
    return (
        {
            str(k): v
            for k, v in raw.items()
            if SLUG_RE.fullmatch(str(k)) and isinstance(v, dict)
        }
        if isinstance(raw, dict)
        else {}
    )


def get_entry(data_dir, slug: str) -> dict | None:
    return _read_registry(data_dir).get(str(slug))


def _write_entry(data_dir, slug: str, entry: dict | None) -> None:
    slug = _check_slug(slug)
    path = registry_path(data_dir)
    with FileLock(path, timeout=15.0):
        reg = _read_registry(data_dir, for_write=True)
        if entry is None:
            reg.pop(slug, None)
        else:
            reg[slug] = entry
        _atomic_json_write_sync(path, reg)


def port_for(data_dir, slug: str) -> int | None:
    """The loopback port a slug's backend listens on, for the proxy."""
    entry = get_entry(data_dir, slug)
    if not entry or entry.get("running") is not True:
        return None
    try:
        port = int(entry.get("port") or 0)
    except (TypeError, ValueError):
        return None
    return port if port in PORT_RANGE else None


def _registry_port(value: Any) -> int | None:
    try:
        port = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    return port if port in PORT_RANGE else None


def _free_port(data_dir, slug: str) -> int:
    taken = {
        port
        for s, e in _read_registry(data_dir).items()
        if s != slug
        for port in [_registry_port(e.get("port"))]
        if port is not None
    }
    for port in PORT_RANGE:
        if port in taken:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    raise SiteServerError("no free backend ports left — delete an unused site backend")


def _port_is_free(port: int) -> bool:
    if port not in PORT_RANGE:
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


# ── docker ────────────────────────────────────────────────────────────────
async def _docker(*args: str, timeout: float = 30.0) -> tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker", *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise SiteServerError("docker is not installed or not on PATH") from exc
    except ValueError as exc:
        raise SiteServerError("docker arguments are not valid") from exc
    try:
        out, err = await communicate_process(proc, timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise SiteServerError(f"docker did not respond within {timeout:.0f}s") from None
    return (
        proc.returncode or 0,
        out.decode(errors="replace"),
        err.decode(errors="replace"),
    )


async def _ensure_image() -> None:
    code, _out, _err = await _docker("image", "inspect", IMAGE, timeout=20)
    if code != 0:
        raise SiteServerError(
            f"site runtime image {IMAGE} is missing; on the Docker host run "
            f"docker build -t {IMAGE} docker/site-runtime, then {SETUP_COMMAND}. "
            "Site starts never build images."
        )


async def _check_host_ready() -> None:
    try:
        ready = (POOL_READY_DIR / "resource-pool-ready").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        ready = ""
    if ready != POOL_READY_TOKEN:
        raise SiteServerError(
            f"site sandbox resource pool is not ready; on the Docker host run {SETUP_COMMAND} "
            "and mount /etc/maxwell-sites read-only at /run/maxwell-sites-policy."
        )
    try:
        memory = int((POOL_CGROUP / "memory.max").read_text().strip())
        swap = int((POOL_CGROUP / "memory.swap.max").read_text().strip())
        quota, period = map(int, (POOL_CGROUP / "cpu.max").read_text().split())
        tasks = int((POOL_CGROUP / "pids.max").read_text().strip())
    except (OSError, ValueError) as exc:
        raise SiteServerError(
            f"site aggregate cgroup is missing/unbounded; run {SETUP_COMMAND} "
            "and mount /sys/fs/cgroup read-only at /run/maxwell-host-cgroup."
        ) from exc
    if not (
        0 < memory <= POOL_MEMORY and swap == 0
        and 0 < quota <= 2 * period and period > 0
        and 0 < tasks <= POOL_TASKS
    ):
        raise SiteServerError(
            f"site aggregate limits changed or exceed 2 CPUs/4GiB/no swap/{POOL_TASKS} "
            f"tasks; run {SETUP_COMMAND} before restarting any backend."
        )
    code, out, err = await _docker("info", "--format", "{{json .}}", timeout=20)
    try:
        info = json.loads(out) if code == 0 else {}
    except json.JSONDecodeError:
        info = {}
    if not (
        isinstance(info, dict)
        and info.get("OSType") == "linux"
        and info.get("CgroupDriver") == "systemd"
        and str(info.get("CgroupVersion")) == "2"
        and "runsc" in (info.get("Runtimes") or {})
    ):
        raise SiteServerError(
            "site sandbox requires Linux Docker with cgroup v2, the systemd "
            f"cgroup driver and registered runsc; run {SETUP_COMMAND} on the host. "
            + err.strip()[:200]
        )


def _owns_labels(labels: str) -> bool:
    """Only this controller's backends count against its admission slots."""
    for label in labels.split(","):
        if label.startswith("maxwell.site.controller="):
            return label.split("=", 1)[1] == CONTROLLER_ID
    return not CONTROLLER_ID


async def _admit_backend(slug: str) -> int:
    # Query the daemon, not the registry: orphaned and stopped backends count.
    code, out, err = await _docker(
        "ps", "-a", "--format", "{{json .}}", timeout=20
    )
    if code != 0:
        raise SiteServerError(f"cannot check backend capacity: {err.strip()[:300]}")
    names = set()
    try:
        for line in out.splitlines():
            row = json.loads(line)
            name = row["Names"]
            labels = row.get("Labels", "")
            if not _owns_labels(labels):
                continue
            if name.startswith(CONTAINER_PREFIX) or any(
                label.startswith("maxwell.site=") for label in labels.split(",")
            ):
                names.add(name)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SiteServerError("cannot read Docker backend capacity; refusing replacement") from exc
    # A replacement keeps its slot, but an already overfull pool fails closed.
    if len(names) > MAX_BACKENDS or (
        len(names) == MAX_BACKENDS and container_name(slug) not in names
    ):
        raise SiteServerError(
            f"backend capacity reached ({len(names)}/{MAX_BACKENDS} containers); "
            "stop/remove an unused backend before deploying another"
        )
    return len(names)


@contextlib.asynccontextmanager
async def _lifecycle(data_dir):
    """Serialize daemon admission and replacements across controller processes."""
    async with _LIFECYCLE_LOCK:
        lock = FileLock(Path(data_dir) / "site_servers_lifecycle", timeout=0)
        deadline = asyncio.get_running_loop().time() + 60
        while True:
            try:
                lock.__enter__()
                break
            except FileLockTimeout:
                if asyncio.get_running_loop().time() >= deadline:
                    raise SiteServerError("another backend lifecycle operation is busy; retry") from None
                await asyncio.sleep(0.05)
        try:
            yield
        finally:
            lock.__exit__(None, None, None)


async def _remove_container(slug: str) -> None:
    """Remove the container and wait until it is really gone.

    ``docker rm -f`` can return while removal is still settling, and a
    container carrying --restart unless-stopped may be mid-restart when we ask.
    Returning early let the next ``docker run`` hit a name conflict, and let
    ``inspect`` read the OLD container's state — which produced confidently
    wrong health diagnoses. So: ask, then confirm it is absent.
    """
    name = container_name(slug)
    _rm_code, _out, rm_err = await _docker("rm", "-f", name, timeout=30)
    for _ in range(100):  # ~20s — docker can be slow while a build is running
        code, _out, _err = await _docker(
            "inspect", "--type", "container", "-f", "{{.Id}}", name, timeout=10
        )
        if code != 0:
            return
        await asyncio.sleep(0.2)
    # Docker can return before a restart/removal has fully settled. Retry
    # regardless of the first exit code; a replacement must not proceed into a
    # name/port collision, and a destroy should make a best effort to kill the
    # service rather than merely deleting its registry row.
    retry_code, _out, retry_err = await _docker("rm", "-f", name, timeout=30)
    if retry_code == 0:
        for _ in range(25):
            code, _out, _err = await _docker(
                "inspect",
                "--type",
                "container",
                "-f",
                "{{.Id}}",
                name,
                timeout=10,
            )
            if code != 0:
                return
            await asyncio.sleep(0.2)
    rm_err = retry_err or rm_err
    raise SiteServerError(
        f"could not remove backend container {name}: "
        f"{(rm_err or 'container is still present').strip()[:300]}"
    )


# ── code ──────────────────────────────────────────────────────────────────
def _safe_rel(raw: Any) -> str | None:
    text = str(raw or "").strip().replace("\\", "/").lstrip("/")
    if not text or len(text) > 120:
        return None
    parts = []
    for part in text.split("/"):
        if not part or part == ".":
            continue
        if (
            part == ".."
            or part.startswith(".")
            or part in {"_data", "_build"}
        ):
            return None
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,60}", part):
            return None
        parts.append(part)
    if not parts or len(parts) > 3:
        return None
    return "/".join(parts)


def parse_files(files: Any) -> dict[str, str]:
    """Accept {"app.py": "..."} or [{"path":..,"content":..}], as elsewhere."""
    raw = files
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as e:
            raise SiteServerError(f"files must be JSON: {e}") from None
    if isinstance(raw, dict) and "path" in raw and "content" in raw:
        raw = [raw]
    if isinstance(raw, list):
        if not all(isinstance(item, dict) for item in raw):
            raise SiteServerError("each server file needs {path, content}")
        pairs = [(i.get("path"), i.get("content")) for i in raw]
    elif isinstance(raw, dict):
        pairs = list(raw.items())
    else:
        raise SiteServerError("files must be an object or a list of {path, content}")
    out: dict[str, str] = {}
    for path, content in pairs:
        rel = _safe_rel(path)
        if not rel:
            raise SiteServerError(f"unsafe server file path: {path!r}")
        if not rel.endswith((".py", ".txt", ".json", ".sql", ".html", ".css", ".js")):
            raise SiteServerError(f"{rel}: server files must be .py/.json/.txt/.sql/.html/.css/.js")
        if isinstance(content, str):
            rendered = content
        else:
            try:
                rendered = json.dumps(content, indent=2, allow_nan=False)
            except (TypeError, ValueError):
                raise SiteServerError(f"{rel}: content must be JSON-serializable") from None
        out[rel] = rendered
    if not out:
        raise SiteServerError("no files given")
    if len(out) > MAX_FILES:
        raise SiteServerError(f"too many server files (max {MAX_FILES})")
    total = sum(len(v.encode("utf-8")) for v in out.values())
    if total > MAX_CODE_BYTES:
        raise SiteServerError(f"server code too large ({total} bytes, max {MAX_CODE_BYTES})")
    return out


# Legacy dependency metadata is retained only to select an already-built image.
# Accept plain/pinned names, never flags or URLs; new package installs are disabled.
PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}(\[[A-Za-z0-9,_-]{1,40}\])?(==[A-Za-z0-9._-]{1,20})?$")
MAX_PACKAGES = 15


def parse_packages(packages: Any) -> list[str]:
    if not packages:
        return []
    raw = packages
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = [p.strip() for p in raw.replace("\n", ",").split(",")]
    if not isinstance(raw, list):
        raise SiteServerError("packages must be a list of pip names")
    out = []
    for item in raw:
        name = str(item or "").strip()
        if not name:
            continue
        if not PACKAGE_RE.fullmatch(name):
            raise SiteServerError(
                f"bad package {name!r} — use a plain pip name, optionally "
                "pinned like 'redis==5.0.1'"
            )
        out.append(name)
    if len(out) > MAX_PACKAGES:
        raise SiteServerError(f"too many packages (max {MAX_PACKAGES})")
    return out


async def build_site_image(data_dir, slug: str, packages: list[str]) -> str:
    """Reuse legacy dependency images; generated code never triggers a build."""
    slug = _check_slug(slug)
    packages = parse_packages(packages)
    if not packages:
        return IMAGE
    previous = get_entry(data_dir, slug) or {}
    if packages != previous.get("packages"):
        raise SiteServerError(
            "new extra packages are disabled: use the shared Python/FastAPI/SQLite "
            "stack. Existing packages may only be reused unchanged."
        )
    tag = IMAGE_PREFIX + slug
    code, _out, err = await _docker("image", "inspect", tag, timeout=20)
    if code != 0:
        raise SiteServerError(
            f"legacy dependency image {tag} is missing; restore that existing image "
            "on the Docker host before restarting. No automatic package builds. "
            + err.strip()[:200]
        )
    return tag


async def _remove_site_image(slug: str) -> None:
    tag = IMAGE_PREFIX + _check_slug(slug)
    code, _out, err = await _docker("image", "rm", "-f", tag, timeout=60)
    if code != 0 and "No such image" not in err:
        raise SiteServerError(f"could not remove legacy backend image {tag}: {err.strip()[:300]}")


def parse_env(env: Any) -> dict[str, str]:
    if not env:
        return {}
    raw = env
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as e:
            raise SiteServerError(f"env must be a JSON object: {e}") from None
    if not isinstance(raw, dict):
        raise SiteServerError("env must be an object of NAME: value")
    out = {}
    for key, value in raw.items():
        key = str(key).strip()
        if not ENV_KEY_RE.fullmatch(key):
            raise SiteServerError(f"bad env name {key!r} — use UPPER_SNAKE_CASE")
        if key in RESERVED_ENV:
            raise SiteServerError(f"{key} is set by the runtime and cannot be overridden")
        if isinstance(value, str):
            text = value
        else:
            try:
                text = json.dumps(value, allow_nan=False)
            except (TypeError, ValueError):
                raise SiteServerError(
                    f"{key} must contain a JSON-serializable value"
                ) from None
        if len(text) > MAX_ENV_VALUE:
            raise SiteServerError(f"{key} is too long (max {MAX_ENV_VALUE} chars)")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            raise SiteServerError(f"{key} contains a control character")
        out[key] = text
    if len(out) > MAX_ENV_KEYS:
        raise SiteServerError(f"too many env vars (max {MAX_ENV_KEYS})")
    return out


def write_code(data_dir, slug: str, files: dict[str, str]) -> list[str]:
    """Replace the server's source. Returns the paths written."""
    target = code_dir(data_dir, slug)
    target.mkdir(parents=True, exist_ok=True)
    prepare_state_dir(data_dir, slug)
    if not isinstance(files, dict) or not files:
        raise SiteServerError("no server files given")
    checked: dict[str, str] = {}
    for rel, content in files.items():
        safe = _safe_rel(rel)
        if not safe:
            raise SiteServerError(f"unsafe server file path: {rel!r}")
        if not safe.endswith(
            (".py", ".txt", ".json", ".sql", ".html", ".css", ".js")
        ):
            raise SiteServerError(
                f"{safe}: server files must be .py/.json/.txt/.sql/.html/.css/.js"
            )
        if not isinstance(content, str):
            raise SiteServerError(f"{safe}: server file content must be a string")
        checked[safe] = content
    if len(checked) > MAX_FILES:
        raise SiteServerError(f"too many server files (max {MAX_FILES})")
    total = sum(len(content.encode("utf-8")) for content in checked.values())
    if total > MAX_CODE_BYTES:
        raise SiteServerError(
            f"server code too large ({total} bytes, max {MAX_CODE_BYTES})"
        )

    # Stage and validate the complete replacement before touching live source.
    # A disk/encoding failure must not leave an otherwise working backend with
    # half of its modules deleted.
    errors = route_mount_errors(slug, checked)
    if errors:
        raise SiteServerError("Invalid backend route mount:\n" + "\n".join(errors))
    stage = target / f".staging-{uuid.uuid4().hex}"
    backup = target / f".backup-{uuid.uuid4().hex}"
    try:
        stage.mkdir()
        for rel, content in checked.items():
            dest = (stage / rel).resolve()
            if stage.resolve() not in dest.parents:
                raise SiteServerError(f"{rel}: path escapes the server directory")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")

        backup.mkdir()
        moved_old: list[Path] = []
        moved_new: list[Path] = []
        try:
            # Keep the persistent _data and generated _build directories out of
            # the replacement while moving every other old entry aside.
            for old in target.iterdir():
                if old.name in {"_data", "_build", stage.name, backup.name}:
                    continue
                destination = backup / old.name
                os.replace(old, destination)
                moved_old.append(destination)
            for staged in stage.iterdir():
                destination = target / staged.name
                os.replace(staged, destination)
                moved_new.append(destination)
        except Exception as exc:
            for new in reversed(moved_new):
                with contextlib.suppress(Exception):
                    if new.is_dir() and not new.is_symlink():
                        shutil.rmtree(new)
                    else:
                        new.unlink()
            for old in reversed(moved_old):
                with contextlib.suppress(Exception):
                    os.replace(old, target / old.name)
            raise SiteServerError(f"could not replace server source: {exc}") from exc
    finally:
        with contextlib.suppress(Exception):
            shutil.rmtree(stage, ignore_errors=True)
        with contextlib.suppress(Exception):
            shutil.rmtree(backup, ignore_errors=True)

    written = sorted(checked)
    prepare_state_dir(data_dir, slug)
    return sorted(written)


def merge_code(data_dir, slug: str, files: dict[str, str]) -> list[str]:
    """Write or overwrite the given server files; leave every other source file alone.

    ``write_code`` is a full snapshot (missing files disappear). This is the
    edit path: fix ``app.py`` without deleting ``helpers.py``.
    """
    slug = _check_slug(slug)
    if not isinstance(files, dict) or not files:
        raise SiteServerError("no server files given")
    checked: dict[str, str] = {}
    for rel, content in files.items():
        safe = _safe_rel(rel)
        if not safe:
            raise SiteServerError(f"unsafe server file path: {rel!r}")
        if not safe.endswith(
            (".py", ".txt", ".json", ".sql", ".html", ".css", ".js")
        ):
            raise SiteServerError(
                f"{safe}: server files must be .py/.json/.txt/.sql/.html/.css/.js"
            )
        if not isinstance(content, str):
            raise SiteServerError(f"{safe}: server file content must be a string")
        checked[safe] = content

    target = code_dir(data_dir, slug)
    target.mkdir(parents=True, exist_ok=True)
    prepare_state_dir(data_dir, slug)
    if "app.py" not in checked and not (target / "app.py").is_file():
        raise SiteServerError("the entry file must be called app.py")

    existing = dict(list_code(data_dir, slug))
    kept = {rel: size for rel, size in existing.items() if rel not in checked}
    if len(kept) + len(checked) > MAX_FILES:
        raise SiteServerError(f"too many server files (max {MAX_FILES})")
    new_bytes = sum(len(content.encode("utf-8")) for content in checked.values())
    kept_bytes = sum(kept.values())
    if kept_bytes + new_bytes > MAX_CODE_BYTES:
        raise SiteServerError(
            f"server code too large ({kept_bytes + new_bytes} bytes, max {MAX_CODE_BYTES})"
        )

    errors = route_mount_errors(slug, checked)
    if errors:
        raise SiteServerError("Invalid backend route mount:\n" + "\n".join(errors))
    for rel, content in checked.items():
        dest = (target / rel).resolve()
        if target.resolve() not in dest.parents:
            raise SiteServerError(f"{rel}: path escapes the server directory")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp")
        try:
            tmp.write_text(content, encoding="utf-8")
            os.replace(tmp, dest)
        except Exception as exc:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise SiteServerError(f"could not write {rel}: {exc}") from exc
    prepare_state_dir(data_dir, slug)
    return sorted(checked)


def patch_code(
    data_dir,
    slug: str,
    rel: str,
    find: str,
    replace: str | None = None,
    *,
    all_hits: bool = False,
) -> str:
    """Swap exact text in one backend file. Returns a one-line result."""
    if not str(find or ""):
        raise SiteServerError("replace needs `find` (the exact text to swap out)")
    safe = _safe_rel(rel or "app.py")
    if not safe:
        raise SiteServerError(f"bad path {rel!r}")
    text = read_code(data_dir, slug, safe)
    if find not in text:
        raise SiteServerError(
            f"`find` text is not in {safe} — it must match byte-for-byte. "
            "Use action=read to see the current file."
        )
    hits = text.count(find)
    if all_hits:
        updated = text.replace(find, replace or "")
    else:
        updated = text.replace(find, replace or "", 1)
    merge_code(data_dir, slug, {safe: updated})
    extra = ""
    if all_hits:
        extra = f" ({hits} occurrence(s))"
    elif hits > 1:
        extra = f" ({hits - 1} more occurrence(s) left alone)"
    return f"Patched {safe}{extra}"


def delete_code_file(data_dir, slug: str, rel: str) -> str:
    """Remove one helper file. ``app.py`` has to stay."""
    safe = _safe_rel(rel)
    if not safe:
        raise SiteServerError(f"bad path {rel!r}")
    if safe == "app.py":
        raise SiteServerError("refusing to delete app.py — write a new one instead")
    base = code_dir(data_dir, slug).resolve()
    path = (base / safe).resolve()
    if base not in path.parents:
        raise SiteServerError(f"{safe} is not in this site's server")
    if not path.is_file():
        raise SiteServerError(f"{safe} is not in this site's server")
    path.unlink()
    return f"Deleted {safe}"


def read_code(data_dir, slug: str, rel: str) -> str:
    safe = _safe_rel(rel)
    if not safe:
        raise SiteServerError(f"bad path {rel!r}")
    base = code_dir(data_dir, slug).resolve()
    path = (base / safe).resolve()
    if base not in path.parents:
        raise SiteServerError(f"{safe} is not in this site's server")
    if not path.is_file():
        raise SiteServerError(f"{safe} is not in this site's server")
    return path.read_text(encoding="utf-8", errors="replace")


def list_code(data_dir, slug: str) -> list[tuple[str, int]]:
    base = code_dir(data_dir, slug)
    if not base.is_dir():
        return []
    out = []
    for path in sorted(base.rglob("*")):
        # _data is the app's database, _build is our generated Dockerfile —
        # neither is source the model wrote, so neither belongs in the listing.
        if (
            path.is_file()
            and not path.is_symlink()
            and not {"_data", "_build"} & set(path.parts)
        ):
            with contextlib.suppress(OSError):
                out.append((str(path.relative_to(base)), path.stat().st_size))
    return out


# ── lifecycle ─────────────────────────────────────────────────────────────
async def _http_ping(port: int) -> str:
    """'ok' when something upstream actually speaks HTTP on this port.

    A plain TCP connect proves nothing: with ``-p`` published, docker-proxy
    accepts the connection whether or not the container process is alive, so
    the old connect-only check called a crash-looping backend healthy. Send a
    real request and require a real status line back.
    """
    writer = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", port), timeout=3
        )
        writer.write(b"GET / HTTP/1.0\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        await asyncio.wait_for(writer.drain(), timeout=3)
        line = await asyncio.wait_for(reader.readline(), timeout=5)
        # Any status counts — a 404 from the app is still the app answering.
        return "ok" if line.startswith(b"HTTP/") else "no HTTP response"
    except (OSError, asyncio.TimeoutError) as e:
        return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
    finally:
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


async def _wait_healthy(port: int, slug: str) -> str:
    """Poll until the backend answers, or say why it never did."""
    deadline = asyncio.get_running_loop().time() + START_TIMEOUT
    last = "timeout"
    crash_since: float | None = None
    while asyncio.get_running_loop().time() < deadline:
        code, out, _err = await _docker(
            "inspect",
            "--type",
            "container",
            "-f",
            "{{.State.Running}} {{.State.Restarting}} {{.RestartCount}} {{.State.ExitCode}}",
            container_name(slug),
            timeout=10,
        )
        if code != 0:
            return "the container disappeared"
        parts = out.split()
        if len(parts) < 2:
            return "could not read container health"
        running, restarting = parts[0] == "true", parts[1] == "true"
        restarts = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        exit_code = parts[3] if len(parts) > 3 else "?"
        now = asyncio.get_running_loop().time()
        if running:
            last = await _http_ping(port)
            if last == "ok":
                # RestartCount is sticky. A container that died once and then
                # came up serving HTTP is healthy.
                return "ok"
            crash_since = None
        elif restarts > 0 or restarting:
            if crash_since is None:
                crash_since = now
            elif now - crash_since >= CRASH_GRACE_SECONDS:
                return f"it keeps crashing on startup (exit code {exit_code})"
        else:
            crash_since = None
        await asyncio.sleep(0.4)
    if crash_since is not None:
        return f"it keeps crashing on startup (exit code {exit_code})"
    return last


async def _start_unlocked(
    data_dir,
    slug: str,
    *,
    env: dict[str, str] | None = None,
    packages: list[str] | None = None,
) -> dict:
    """(Re)launch the site's backend container. Returns its registry entry."""
    slug = _check_slug(slug)
    source = code_dir(data_dir, slug)
    if not (source / "app.py").is_file():
        raise SiteServerError(
            "no app.py for this site — write the server first (it must listen on 0.0.0.0:$PORT)"
        )
    previous = _read_registry(data_dir, for_write=True).get(slug) or {}
    sites_owner = ""
    try:
        raw = json.loads((Path(data_dir) / "sites.json").read_text(encoding="utf-8"))
        row = raw.get(slug) if isinstance(raw, dict) else None
        sites_owner = str(row.get("user_id") or "") if isinstance(row, dict) else ""
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        sites_owner = ""
    if previous and not sites_owner:
        await _clear_state(data_dir, slug)
        previous = {}
    await _check_host_ready()
    await _admit_backend(slug)
    await _ensure_image()
    if not previous:
        # No registry row, or the site no longer has an owner: never hand the
        # previous tenant's database to a new claim of this slug.
        await _clear_state(data_dir, slug)
    if env is None:
        previous_env = previous.get("env")
        env = (
            {k: str(v) for k, v in previous_env.items()}
            if isinstance(previous_env, dict)
            else {}
        )
    env = parse_env(env)
    if packages is None:
        previous_packages = previous.get("packages")
        packages = list(previous_packages) if isinstance(previous_packages, list) else []
    packages = parse_packages(packages)
    image = await build_site_image(data_dir, slug, packages)
    persistent = prepare_state_dir(data_dir, slug)

    await _remove_container(slug)
    previous_port = _registry_port(previous.get("port"))
    port = previous_port if previous_port is not None else _free_port(data_dir, slug)
    # The port is reused across restarts, so wait for the old listener to
    # actually stop answering. Without this the first health ping can be
    # served by the container we just removed, and a broken replacement
    # reports itself healthy.
    for _ in range(20):
        if await _http_ping(port) != "ok":
            break
        await asyncio.sleep(0.25)
    if not _port_is_free(port):
        # The old container may have vanished while another local service
        # claimed its port. Never publish a site backend onto that service.
        port = _free_port(data_dir, slug)
    args = [
        "run", "-d",
        "--name", container_name(slug),
        "--label", f"maxwell.site={slug}",
        *(["--label", f"maxwell.site.controller={CONTROLLER_ID}"] if CONTROLLER_ID else []),
        "--runtime", "runsc",
        "--cgroup-parent", POOL_SLICE,
        "--restart", "unless-stopped",
        "--log-driver", "json-file",
        "--log-opt", "max-size=2m",
        "--log-opt", "max-file=2",
        "--memory", MEMORY,
        "--memory-swap", MEMORY,
        "--cpus", CPUS,
        "--pids-limit", PIDS,
        "--ulimit", "nofile=512:1024",
        "--security-opt", "no-new-privileges:true",
        "--cap-drop", "ALL",
        "--user", f"{SITE_UID}:{SITE_GID}",
        "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=32m,mode=1777",
        "-p", f"127.0.0.1:{port}:{CONTAINER_PORT}",
        "-v", f"{docker_bind_path(source.resolve())}:/app:ro",
        "-v", f"{docker_bind_path(persistent.resolve())}:/data:rw",
        "-e", f"PORT={CONTAINER_PORT}",
        "-e", f"SITE_SLUG={slug}",
        "-e", f"SITE_BASE_PATH={server_path(slug)}",
    ]
    for key, value in (env or {}).items():
        args.extend(["-e", f"{key}={value}"])
    args.append(image)

    code, _out, err = await _docker(*args, timeout=60)
    if code != 0:
        if previous:
            failed = dict(previous)
            failed.update(
                {
                    "port": port,
                    "env": env,
                    "packages": packages,
                    "running": False,
                    "health": f"start failed: {err.strip()[:300]}",
                    "container": container_name(slug),
                    "image": image,
                }
            )
            _write_entry(data_dir, slug, failed)
        raise SiteServerError(f"could not start the backend: {err.strip()[:300]}")

    health = await _wait_healthy(port, slug)
    entry = {
        "port": port,
        "env": env or {},
        "packages": packages or [],
        "running": health == "ok",
        "health": health,
        "container": container_name(slug),
        "image": image,
    }
    _write_entry(data_dir, slug, entry)
    if health != "ok":
        # Grab the logs BEFORE tearing it down — they are the only thing that
        # tells the model what to fix. Then remove it, so a broken app is not
        # left crash-looping forever holding a port.
        tail = boot_failure_excerpt(await logs(data_dir, slug, lines=200))
        try:
            await _remove_container(slug)
        except SiteServerError as exc:
            raise SiteServerError(
                f"the backend never came up: {health}; cleanup also failed: {exc}\n"
                f"Its last output:\n{tail}"
            ) from exc
        if not tail or tail.strip() in {"(no output yet)", ""}:
            tail = (
                "(no output yet) — app.py returned without printing. "
                "It must start a server (waitress/uvicorn) on 0.0.0.0:$PORT "
                "and stay in the foreground; falling off the end of the file "
                "exits 0 and Docker restarts it."
            )
        raise SiteServerError(
            f"the backend never came up: {health}.\n"
            "It must listen on 0.0.0.0:$PORT and stay in the foreground.\n"
            f"Its last output:\n{tail}"
        )
    return entry


def boot_failure_excerpt(text: str, *, limit: int = 6000) -> str:
    """The last traceback whole, or the tail of the log, capped from the front.

    Thirty lines of a crash loop used to be the bottom half of one traceback:
    the error line made it, the file and import that caused it did not.
    """
    text = str(text or "").strip()
    marker = text.rfind("Traceback (most recent call last):")
    excerpt = text[marker:] if marker >= 0 else text
    if len(excerpt) > limit:
        # Keep the end; that's where the exception type and message live.
        excerpt = "…\n" + excerpt[-limit:]
    return excerpt


async def start(
    data_dir,
    slug: str,
    *,
    env: dict[str, str] | None = None,
    packages: list[str] | None = None,
) -> dict:
    # Port selection, container replacement, and registry writes form one
    # lifecycle operation. Serialize them so two overlapping tool calls cannot
    # choose the same port or race through the same container name.
    async with _lifecycle(data_dir):
        return await _start_unlocked(
            data_dir, slug, env=env, packages=packages
        )


async def _stop_unlocked(data_dir, slug: str) -> bool:
    """Stop and remove the container; keep the code, the data, and the env."""
    slug = _check_slug(slug)
    entry = get_entry(data_dir, slug)
    await _remove_container(slug)
    if entry:
        entry = dict(entry)
        entry["running"] = False
        entry["health"] = "stopped"
        _write_entry(data_dir, slug, entry)
    return bool(entry)


async def stop(data_dir, slug: str) -> bool:
    async with _lifecycle(data_dir):
        return await _stop_unlocked(data_dir, slug)


async def _clear_state(data_dir, slug: str) -> None:
    """Empty the site's writable /data, including directories it owns."""
    state = state_dir(data_dir, slug)
    if not state.exists():
        return
    try:
        await asyncio.to_thread(shutil.rmtree, state)
        return
    except OSError:
        pass
    script = (
        "import os,shutil,sys\n"
        "root='/cleanup'\n"
        "failed=False\n"
        "for name in os.listdir(root):\n"
        "    path=os.path.join(root,name)\n"
        "    try:\n"
        "        if os.path.isdir(path) and not os.path.islink(path):\n"
        "            shutil.rmtree(path)\n"
        "        else:\n"
        "            os.unlink(path)\n"
        "    except OSError:\n"
        "        failed=True\n"
        "sys.exit(1 if failed else 0)\n"
    )
    code, out, err = await _docker(
        "run", "--rm", "--network", "none", "--read-only",
        "--memory", "128m", "--memory-swap", "128m", "--pids-limit", "32",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m",
        "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
        "--user", f"{SITE_UID}:{SITE_GID}",
        "-v", f"{docker_bind_path(state.resolve())}:/cleanup:rw",
        "--entrypoint", "python3", IMAGE, "-c", script, timeout=60,
    )
    if code != 0:
        raise SiteServerError(
            "could not remove site data: "
            + ((err or out).strip()[:300] or "cleanup container failed")
        )
    with contextlib.suppress(FileNotFoundError):
        await asyncio.to_thread(shutil.rmtree, state)


async def _remove_tree(data_dir, slug: str) -> None:
    """Remove a site's code and data, including files the site owns.

    The controller runs with cap_drop=ALL and is "other" to files the backend
    created (often 0700 uid 10001), so a plain rmtree can fail halfway. Clear
    /data from a one-shot container running as the site uid, then remove the
    remaining controller-owned tree.
    """
    source = code_dir(data_dir, slug)
    if not source.exists():
        return
    try:
        await asyncio.to_thread(shutil.rmtree, source)
        return
    except OSError:
        pass
    await _clear_state(data_dir, slug)
    await asyncio.to_thread(shutil.rmtree, source)


async def _destroy_unlocked(data_dir, slug: str) -> None:
    """Site is gone: container, code, database, secrets, registry row."""
    slug = _check_slug(slug)
    # Drop the registry row (and the env secrets in it) first. Any later
    # teardown failure must not leave credentials available to a new owner.
    _write_entry(data_dir, slug, None)
    await _remove_container(slug)
    await _remove_site_image(slug)
    await _remove_tree(data_dir, slug)


async def destroy(data_dir, slug: str) -> None:
    async with _lifecycle(data_dir):
        await _destroy_unlocked(data_dir, slug)


async def logs(data_dir, slug: str, lines: int = 0) -> str:
    try:
        lines = int(lines or 0)
    except (TypeError, ValueError):
        lines = 0
    tail = str(lines) if lines > 0 else "all"
    code, out, err = await _docker(
        "logs", "--tail", tail, container_name(slug), timeout=20
    )
    if code != 0:
        return "(no container — the backend is not running)"
    text = (out + err).strip()
    return text if text else "(no output yet)"


async def status(data_dir, slug: str) -> str:
    entry = get_entry(data_dir, slug)
    if not entry:
        return "no backend server for this site"
    code, out, _err = await _docker(
        "inspect", "--type", "container", "-f", "{{.State.Status}} {{.RestartCount}}",
        container_name(slug), timeout=15,
    )
    live = out.strip() if code == 0 else "absent"
    files = ", ".join(f"{n} ({s}B)" for n, s in list_code(data_dir, slug)) or "no files"
    raw_env = entry.get("env")
    secrets = ", ".join(sorted(raw_env)) if isinstance(raw_env, dict) else "none"
    raw_packages = entry.get("packages")
    extra = (
        ", ".join(str(package) for package in raw_packages)
        if isinstance(raw_packages, list)
        else ""
    ) or "none (baked-in toolkit only)"
    return (
        f"container {live} on 127.0.0.1:{entry.get('port')} "
        f"(public path {server_path(slug)}/...)\nfiles: {files}\nenv: {secrets}\n"
        f"extra packages: {extra}\n"
        f"new/restarted runtime: gVisor runsc, uid {SITE_UID}, no capabilities; "
        f"{MEMORY} RAM/no swap, {CPUS} CPU, {PIDS} PIDs, 32MiB tmpfs, 4MiB logs\n"
        f"shared pool: {POOL_SLICE}, 2 CPUs, 4GiB RAM/no swap, "
        f"{POOL_TASKS} tasks, at most {MAX_BACKENDS} containers. "
        "Legacy containers retain their old settings until restarted."
    )


async def reconcile(data_dir) -> None:
    """On boot: mark missing containers absent without discarding restart config.

    Docker restarts existing containers itself. A missing container must not
    erase its environment, package metadata or persistent data.
    """
    for slug, entry in list(_read_registry(data_dir).items()):
        if entry.get("running") is not True:
            continue
        code, out, _err = await _docker(
            "inspect", "--type", "container", "-f", "{{.State.Running}}",
            container_name(slug), timeout=15,
        )
        alive = code == 0 and out.strip() == "true"
        if alive:
            continue
        if code != 0:
            logger.info("Site backend %s has no container any more; marking absent", slug)
            absent = dict(entry)
            absent.update(running=False, health="container absent")
            _write_entry(data_dir, slug, absent)
        else:
            try:
                await start(data_dir, slug)
                logger.info("Restarted site backend %s", slug)
            except SiteServerError as e:
                logger.warning("Site backend %s would not restart: %s", slug, e)


# ── what the model is told ────────────────────────────────────────────────
EXAMPLE_APP = '''import os, sqlite3
from contextlib import closing
from fastapi import FastAPI
from pydantic import BaseModel
import uvicorn

app = FastAPI()
DB = "/data/app.db"          # only /data survives a restart

def db():
    conn = sqlite3.connect(DB, timeout=5)
    conn.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, text TEXT)")
    conn.commit()
    return conn

class Note(BaseModel):
    text: str

@app.get("/notes")           # the page fetches api/notes
def list_notes():
    with closing(db()) as conn:
        rows = conn.execute("SELECT id, text FROM notes ORDER BY id DESC LIMIT 100").fetchall()
    return [{"id": row[0], "text": row[1]} for row in rows]

@app.post("/notes")
def add_note(note: Note):
    with closing(db()) as conn:
        conn.execute("INSERT INTO notes (text) VALUES (?)", (note.text,))
        conn.commit()
    return {"ok": True}

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ["PORT"]),
                workers=1, reload=False, limit_concurrency=32, backlog=64)
'''


def contract(slug: str, *, public_base_url: str = "") -> str:
    """The rules a site backend has to follow, handed back in tool results."""
    return (
        f"Backend server for {slug}:\n"
        + client_guide(slug, public_base_url=public_base_url) + "\n"
        "  One mount   : define each local route once; do not duplicate router prefixes.\n"
        "  Entry       : app.py, listening on 0.0.0.0:$PORT (the runtime sets PORT).\n"
        "  Standard    : Python 3.12 + FastAPI/Uvicorn + stdlib sqlite3; one worker, "
        "no reload, limit_concurrency=32, backlog=64. Flask/waitress remain "
        "installed for existing apps. Also available: websockets, python-multipart, "
        "sqlalchemy, bcrypt, pyjwt, itsdangerous, requests, httpx, jinja2, pillow, "
        "python-chess (import chess, shared runtime). "
        "No new extra packages; existing dependency images can be reused unchanged.\n"
        "  WebSockets  : supported end to end — use FastAPI + uvicorn (waitress "
        "cannot do sockets). This is how you build multiplayer, live chat, or "
        "anything pushed to clients. SSE and streaming responses work too.\n"
        "  Writable    : /data only, and it persists. /app is read-only. Put the "
        "database at /data/app.db.\n"
        "  Secrets     : pass env={\"API_KEY\": \"...\"} — held outside the site "
        "directory, never served, never echoed back. Read with os.environ.\n"
        "  Outbound    : allowed, so this is where a key-carrying API call belongs.\n"
        "  Isolation   : gVisor runsc, uid 10001, no capabilities, no Docker socket; "
        "only private source/data mounts. Docker host setup is required.\n"
        "  Limits      : per site 256MiB RAM/no swap, 0.5 CPU, 128 PIDs, 32MiB tmpfs, "
        "4MiB rotated logs. Aggregate maxwell-sites.slice: 2 CPUs, 4GiB RAM/no swap, "
        "2048 tasks; at most 64 managed containers including stopped ones. "
        "Proxy: 32 concurrent requests per site/128 total; busy returns 503.\n"
        "  Logs        : site_server(action=logs) — stdout/stderr, your prints included.\n"
        "  Edit        : action=write merges files (helpers stay). action=replace "
        "patches exact text. action=deploy replaces the whole snapshot. "
        "Always restart happens for you after a code change."
    )


EXAMPLE_MULTIPLAYER = '''# Multiplayer / live chat: FastAPI + uvicorn, because waitress cannot do
# WebSockets. The browser connects to  new WebSocket(
#   location.origin.replace("http", "ws") + "/bot/<slug>/api/ws")
import os, json, sqlite3
from fastapi import FastAPI, WebSocket, WebSocketDisconnect

app = FastAPI()
room: list[WebSocket] = []

@app.websocket("/ws")
async def ws(sock: WebSocket):
    await sock.accept()
    room.append(sock)
    try:
        while True:
            msg = await sock.receive_text()
            for peer in list(room):        # broadcast to everyone else
                if peer is not sock:
                    try:
                        await peer.send_text(msg)
                    except Exception:
                        room.remove(peer)
    except WebSocketDisconnect:
        pass
    finally:
        if sock in room:
            room.remove(sock)

@app.get("/players")
def players():
    return {"connected": len(room)}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ["PORT"]),
                workers=1, reload=False, limit_concurrency=32, backlog=64)
'''
