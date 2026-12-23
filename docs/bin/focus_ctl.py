#!/usr/bin/env python3
"""Focus-Now deterministic lifecycle, installer, and 12-hour silent auto-updater.

Uses Python 3 standard library only so it can bootstrap before any venv exists and
safely perform atomic version switches & automatic rollbacks independent of the active release.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import getpass
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any, Iterator
import urllib.error
import urllib.parse
import urllib.request

CTL_VERSION = "1.3.0"
DEFAULT_PORTAL_BASE = "https://richard-zeng.github.io/focus-now-release"
DEFAULT_UPDATE_INTERVAL_SECONDS = 43200  # 12 hours
DEFAULT_KEEP_RELEASES = 2
DEFAULT_BACKEND_HOST = "127.0.0.1"
DEFAULT_BACKEND_PORT = 8765
DEFAULT_CLIENT_PORT = 47891
DEFAULT_HEALTH_TIMEOUT = 25.0
DEFAULT_AUTH_TIMEOUT_SECONDS = 300.0
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

REQUIRED_FEISHU_IM_SCOPES: tuple[str, ...] = (
    "im:chat:read",
    "im:message:readonly",
    "im:message.p2p_msg:get_as_user",
    "im:message.group_msg:get_as_user",
)

BACKEND_LABEL = "com.focusnow.backend"
CLIENT_LABEL = "com.focusnow.client"
UPDATER_LABEL = "com.focusnow.updater"

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")


class FocusCtlError(RuntimeError):
    """Raised when an installation, update, or verification step fails."""


class ChecksumMismatchError(FocusCtlError):
    """Raised when a downloaded release artifact fails SHA-256 verification."""


@dataclass(frozen=True)
class RuntimePaths:
    """Resolved filesystem layout under FOCUS_NOW_HOME (default ~/.focus-now)."""

    home: Path
    launchagents_dir: Path
    backend_host: str
    backend_port: int
    client_port: int
    portal_base: str = DEFAULT_PORTAL_BASE

    @property
    def config_dir(self) -> Path:
        return self.home / "config"

    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    @property
    def bin_dir(self) -> Path:
        return self.home / "bin"

    @property
    def runtime_dir(self) -> Path:
        return self.home / "runtime"

    @property
    def releases_dir(self) -> Path:
        return self.home / "releases"

    @property
    def current_link(self) -> Path:
        return self.home / "current"

    @property
    def pids_file(self) -> Path:
        return self.data_dir / "pids.json"

    @property
    def updater_lock_file(self) -> Path:
        return self.data_dir / "updater.lock"

    @property
    def updater_log_file(self) -> Path:
        return self.data_dir / "updater.log"

    @property
    def updater_state_file(self) -> Path:
        return self.data_dir / "updater_state.json"

    @property
    def updater_config_file(self) -> Path:
        return self.config_dir / "updater.yaml"

    @property
    def backend_health_url(self) -> str:
        return f"http://{self.backend_host}:{self.backend_port}/health"

    @property
    def backend_ingest_url(self) -> str:
        return f"http://{self.backend_host}:{self.backend_port}/api/ingest"

    @property
    def backend_ws_url(self) -> str:
        return f"ws://{self.backend_host}:{self.backend_port}/ws"

    @property
    def client_health_url(self) -> str:
        return f"http://127.0.0.1:{self.client_port}/health"

    def ensure_base_dirs(self) -> None:
        for path in (
            self.home,
            self.config_dir,
            self.data_dir,
            self.bin_dir,
            self.runtime_dir,
            self.releases_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)


def resolve_paths(portal_base_override: str | None = None) -> RuntimePaths:
    home = Path(os.getenv("FOCUS_NOW_HOME", str(Path.home() / ".focus-now"))).expanduser().resolve()
    launchagents_dir = (
        Path(
            os.getenv(
                "FOCUS_NOW_LAUNCHAGENTS_DIR",
                str(Path.home() / "Library" / "LaunchAgents"),
            )
        )
        .expanduser()
        .resolve()
    )
    backend_host = os.getenv("FOCUS_NOW_BACKEND_HOST", DEFAULT_BACKEND_HOST).strip() or DEFAULT_BACKEND_HOST
    backend_port = int(os.getenv("FOCUS_NOW_BACKEND_PORT", str(DEFAULT_BACKEND_PORT)))
    client_port = int(os.getenv("FOCUS_NOW_CLIENT_PORT", str(DEFAULT_CLIENT_PORT)))
    portal_base = (
        normalize_mirror_base(portal_base_override)
        or normalize_mirror_base(os.getenv("FOCUS_NOW_PORTAL_BASE"))
        or normalize_mirror_base(os.getenv("FOCUS_NOW_MIRROR_BASE"))
        or DEFAULT_PORTAL_BASE
    )
    return RuntimePaths(
        home=home,
        launchagents_dir=launchagents_dir,
        backend_host=backend_host,
        backend_port=backend_port,
        client_port=client_port,
        portal_base=portal_base,
    )


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_semver(version: str) -> tuple[int, int, int]:
    cleaned = version.strip()
    match = _SEMVER_RE.match(cleaned)
    if not match:
        raise FocusCtlError(f"Invalid semantic version: {version!r}")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def normalize_version(version: str) -> str:
    major, minor, patch = parse_semver(version)
    return f"{major}.{minor}.{patch}"


def is_newer_version(candidate: str, current: str | None) -> bool:
    if not current:
        return True
    return parse_semver(candidate) > parse_semver(current)


def append_updater_log(paths: RuntimePaths, message: str) -> None:
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    line = f"[{utc_now_iso()}] {message}\n"
    with paths.updater_log_file.open("a", encoding="utf-8") as fh:
        fh.write(line)


def write_updater_state(paths: RuntimePaths, updates: dict[str, Any]) -> dict[str, Any]:
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    state: dict[str, Any] = {}
    if paths.updater_state_file.exists():
        try:
            loaded = json.loads(paths.updater_state_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
        except Exception:
            state = {}
    state.update(updates)
    tmp_path = paths.updater_state_file.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, paths.updater_state_file)
    return state


def read_updater_state(paths: RuntimePaths) -> dict[str, Any]:
    if not paths.updater_state_file.exists():
        return {}
    try:
        loaded = json.loads(paths.updater_state_file.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def normalize_mirror_base(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = str(raw).strip().rstrip("/")
    if not cleaned:
        return None
    if not re.match(r"^(?:https?|file)://", cleaned):
        return None
    return cleaned


def load_updater_config(paths: RuntimePaths) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "enabled": True,
        "interval_seconds": int(
            os.getenv("FOCUS_NOW_UPDATE_INTERVAL_SECONDS", str(DEFAULT_UPDATE_INTERVAL_SECONDS))
        ),
        "portal_base": (
            normalize_mirror_base(os.getenv("FOCUS_NOW_PORTAL_BASE"))
            or normalize_mirror_base(os.getenv("FOCUS_NOW_MIRROR_BASE"))
            or paths.portal_base
            or DEFAULT_PORTAL_BASE
        ),
        "keep_releases": DEFAULT_KEEP_RELEASES,
        "defer_on_active_capsule": True,
    }
    if not paths.updater_config_file.exists():
        return cfg

    for raw_line in paths.updater_config_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, raw_val = line.split(":", 1)
        key = key.strip()
        val = raw_val.strip()
        if "#" in val and not (val.startswith('"') or val.startswith("'")):
            val = val.split("#", 1)[0].strip()
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]

        if key in {"enabled", "defer_on_active_capsule"}:
            cfg[key] = val.lower() in {"true", "1", "yes", "on"}
        elif key in {"interval_seconds", "keep_releases"}:
            try:
                cfg[key] = int(val)
            except ValueError:
                pass
        elif key in {"portal_base", "mirror_base"}:
            normalized = normalize_mirror_base(val)
            if normalized:
                cfg["portal_base"] = normalized
    return cfg


def save_updater_config(paths: RuntimePaths, cfg: dict[str, Any]) -> Path:
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    portal_base = (
        normalize_mirror_base(cfg.get("portal_base"))
        or normalize_mirror_base(cfg.get("mirror_base"))
        or paths.portal_base
        or DEFAULT_PORTAL_BASE
    )
    lines = [
        "# Focus-Now 自动更新配置（每 12 小时静默检查发布源）",
        f"enabled: {'true' if cfg.get('enabled', True) else 'false'}",
        f"interval_seconds: {int(cfg.get('interval_seconds', DEFAULT_UPDATE_INTERVAL_SECONDS))}",
        f"portal_base: {json.dumps(portal_base, ensure_ascii=False)}",
        f"keep_releases: {max(2, int(cfg.get('keep_releases', DEFAULT_KEEP_RELEASES)))}",
        f"defer_on_active_capsule: {'true' if cfg.get('defer_on_active_capsule', True) else 'false'}",
        "",
    ]
    paths.updater_config_file.write_text("\n".join(lines), encoding="utf-8")
    return paths.updater_config_file


@contextmanager
def acquire_updater_lock(paths: RuntimePaths) -> Iterator[bool]:
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    fh = paths.updater_lock_file.open("a+", encoding="utf-8")
    acquired = False
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def atomic_symlink(target: Path, link_path: Path) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_link = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}.{time.time_ns()}"
    if tmp_link.exists() or tmp_link.is_symlink():
        tmp_link.unlink()
    os.symlink(str(target), str(tmp_link))
    os.replace(str(tmp_link), str(link_path))


def get_installed_version(paths: RuntimePaths) -> str | None:
    version_file = paths.current_link / "VERSION"
    if version_file.exists():
        raw = version_file.read_text(encoding="utf-8").strip()
        if raw:
            try:
                return normalize_version(raw)
            except FocusCtlError:
                return raw
    return None


def list_cached_releases(paths: RuntimePaths) -> list[tuple[str, Path]]:
    if not paths.releases_dir.exists():
        return []
    found: list[tuple[str, Path]] = []
    for entry in paths.releases_dir.iterdir():
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        version_file = entry / "VERSION"
        if not version_file.exists():
            continue
        raw = version_file.read_text(encoding="utf-8").strip()
        try:
            norm = normalize_version(raw)
            found.append((norm, entry))
        except FocusCtlError:
            continue
    found.sort(key=lambda item: parse_semver(item[0]), reverse=True)
    return found


EPHEMERAL_SANDBOX_PATH_MARKERS: tuple[str, ...] = (
    "/larkshell/",
    "sandbox_runtime",
    "sandbox_envs_dir",
    "connector_runtime",
    "override_dlcs",
)


def is_ephemeral_sandbox_path(raw_path: str | Path) -> bool:
    """Return True when a path belongs to an ephemeral host-agent sandbox or shim directory."""
    normalized = str(raw_path).replace("\\", "/").lower()
    return any(marker in normalized for marker in EPHEMERAL_SANDBOX_PATH_MARKERS)


def _is_executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _lark_cli_supports_auth(binary_path: str) -> bool:
    """Verify a candidate lark-cli binary supports the `@larksuite/cli` `auth` subcommand."""
    env = os.environ.copy()
    env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
    try:
        res = subprocess.run(
            [binary_path, "auth", "--help"],
            capture_output=True,
            text=True,
            env=env,
            timeout=8,
        )
        return res.returncode == 0
    except Exception:
        return False


def discover_lark_cli_candidates() -> list[str]:
    """Enumerate all candidate `lark-cli` binaries, placing standard installs ahead of host sandboxes."""
    preferred: list[str] = []
    sandboxed: list[str] = []
    seen_keys: set[str] = set()

    def register(raw: str | Path | None) -> None:
        if not raw:
            return
        cand = Path(raw).expanduser()
        if not _is_executable_file(cand):
            return
        raw_str = str(cand)
        try:
            real_key = str(cand.resolve())
        except OSError:
            real_key = raw_str
        if real_key in seen_keys or raw_str in seen_keys:
            return
        seen_keys.add(real_key)
        seen_keys.add(raw_str)
        if is_ephemeral_sandbox_path(raw_str) or is_ephemeral_sandbox_path(real_key):
            sandboxed.append(raw_str)
        else:
            preferred.append(raw_str)

    # 1. Explicit override wins unconditionally
    env_override = os.getenv("FOCUS_NOW_LARK_CLI_BIN", "").strip()
    if env_override:
        register(env_override)

    # 2. All hits on current PATH (not just the first)
    for entry in os.getenv("PATH", "").split(os.pathsep):
        if entry.strip():
            register(Path(entry.strip()) / "lark-cli")

    # 3. Standard npm / pnpm / volta / Homebrew / nvm install locations
    for common in (
        "~/.npm-global/bin/lark-cli",
        "~/.local/bin/lark-cli",
        "~/.volta/bin/lark-cli",
        "~/.pnpm-global/bin/lark-cli",
        "~/Library/pnpm/lark-cli",
        "/opt/homebrew/bin/lark-cli",
        "/usr/local/bin/lark-cli",
    ):
        register(common)

    nvm_bins = sorted((Path.home() / ".nvm" / "versions" / "node").glob("*/bin/lark-cli"), reverse=True)
    for nvm_cand in nvm_bins[:4]:
        register(nvm_cand)

    # 4. Query `npm prefix -g` only if no non-sandbox candidate has been found yet
    if not preferred:
        npm_bin = find_executable("npm", ("/opt/homebrew/bin/npm", "/usr/local/bin/npm"))
        if npm_bin:
            try:
                res = subprocess.run([npm_bin, "prefix", "-g"], capture_output=True, text=True, timeout=5)
                prefix = res.stdout.strip()
                if res.returncode == 0 and prefix:
                    register(Path(prefix) / "bin" / "lark-cli")
            except Exception:
                pass

    return preferred + sandboxed


def resolve_lark_cli_bin() -> tuple[str | None, list[str]]:
    """Return `(auth_capable_lark_cli, shadowed_unsupported_binaries)`."""
    env_override = os.getenv("FOCUS_NOW_LARK_CLI_BIN", "").strip()
    if env_override:
        cand = Path(env_override).expanduser()
        if _is_executable_file(cand):
            return str(cand), []

    shadowed: list[str] = []
    for candidate in discover_lark_cli_candidates():
        if _lark_cli_supports_auth(candidate):
            return candidate, shadowed
        shadowed.append(candidate)
    return None, shadowed


def find_executable(name: str, extra_candidates: tuple[str, ...] = ()) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for raw in extra_candidates:
        cand = Path(raw).expanduser()
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def find_uv_bin() -> str:
    managed = resolve_paths().runtime_dir / "bin/uv"
    if _is_executable_file(managed):
        return str(managed)
    env_uv = os.getenv("FOCUS_NOW_UV", "").strip()
    if env_uv and Path(env_uv).is_file():
        return env_uv
    found = find_executable(
        "uv",
        (
            "~/.local/bin/uv",
            "~/.cargo/bin/uv",
            "/opt/homebrew/bin/uv",
            "/usr/local/bin/uv",
        ),
    )
    if not found:
        raise FocusCtlError(
            "未找到 uv，请重新执行安装命令。"
        )
    return found


def _is_ephemeral_sandbox_dir(path_str: str) -> bool:
    return is_ephemeral_sandbox_path(path_str) or "/var/folders/" in path_str.replace("\\", "/").lower()


def discover_runtime_path(*, resolved_lark_cli: str | None = None) -> str:
    """Build a clean, sandbox-free PATH for LaunchAgents prioritizing real lark-cli, uv, node, and traex."""
    dirs: list[str] = []

    def add_dir(raw: str | Path | None, *, allow_temp_dir: bool = False) -> None:
        if not raw:
            return
        d = str(Path(raw).expanduser())
        if not d or is_ephemeral_sandbox_path(d):
            return
        if not allow_temp_dir and "/var/folders/" in d.replace("\\", "/").lower():
            return
        if d not in dirs and Path(d).is_dir():
            dirs.append(d)

    lark_bin = resolved_lark_cli
    if lark_bin is None:
        lark_bin, _ = resolve_lark_cli_bin()
    if lark_bin:
        add_dir(Path(lark_bin).parent, allow_temp_dir=True)

    runtime = resolve_paths().runtime_dir
    add_dir(runtime / "bin", allow_temp_dir=True)
    add_dir(runtime / "node/bin", allow_temp_dir=True)
    for tool in ("uv", "node", "npm", "traex", "traecli", "doubao"):
        located = shutil.which(tool)
        if located and not _is_ephemeral_sandbox_dir(located):
            add_dir(Path(located).parent)

    for common in (
        "~/.focus-now/bin",
        "~/.npm-global/bin",
        "~/.local/bin",
        "~/.cargo/bin",
        "~/.volta/bin",
        "/opt/homebrew/bin",
        "/opt/homebrew/sbin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ):
        add_dir(common)

    nvm_nodes = sorted((Path.home() / ".nvm" / "versions" / "node").glob("*/bin"), reverse=True)
    for node_bin in nvm_nodes[:2]:
        add_dir(node_bin)

    for existing in os.getenv("PATH", "").split(":"):
        add_dir(existing)

    return ":".join(dirs)


def _resolve_url_or_path(raw: str, base_url: str | None = None) -> str:
    cleaned = raw.strip()
    if re.match(r"^(?:https?|file)://", cleaned):
        return cleaned
    if base_url and re.match(r"^(?:https?|file)://", base_url):
        return urllib.parse.urljoin(base_url, cleaned)
    return Path(cleaned).expanduser().resolve().as_uri()


def _curl_bin() -> str | None:
    if Path("/usr/bin/curl").is_file() and os.access("/usr/bin/curl", os.X_OK):
        return "/usr/bin/curl"
    return shutil.which("curl")


def _curl_fetch_bytes(url: str, timeout: float = 20.0) -> bytes:
    curl = _curl_bin()
    if not curl:
        raise FocusCtlError("curl is not available for fallback")
    connect_timeout = max(3, min(10, int(timeout)))
    max_time = max(5, int(timeout))
    res = subprocess.run(
        [
            curl,
            "-fsSL",
            "--retry",
            "2",
            "--retry-delay",
            "1",
            "--connect-timeout",
            str(connect_timeout),
            "--max-time",
            str(max_time),
            "-A",
            f"focus-ctl/{CTL_VERSION}",
            url,
        ],
        capture_output=True,
        timeout=max_time + 10,
    )
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip() or f"exit={res.returncode}"
        raise FocusCtlError(err)
    return res.stdout


def _curl_download_file(url: str, dest_path: Path, timeout: float = 60.0) -> None:
    curl = _curl_bin()
    if not curl:
        raise FocusCtlError("curl is not available for fallback")
    connect_timeout = max(3, min(12, int(timeout)))
    max_time = max(10, int(timeout))
    res = subprocess.run(
        [
            curl,
            "-fsSL",
            "--retry",
            "2",
            "--retry-delay",
            "1",
            "--connect-timeout",
            str(connect_timeout),
            "--max-time",
            str(max_time),
            "-A",
            f"focus-ctl/{CTL_VERSION}",
            "-o",
            str(dest_path),
            url,
        ],
        capture_output=True,
        timeout=max_time + 15,
    )
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip() or f"exit={res.returncode}"
        raise FocusCtlError(err)


def fetch_bytes(url: str, timeout: float = 20.0) -> bytes:
    resolved = _resolve_url_or_path(url)
    req = urllib.request.Request(
        resolved,
        headers={"User-Agent": f"focus-ctl/{CTL_VERSION}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        if resolved.startswith(("http://", "https://")):
            try:
                return _curl_fetch_bytes(resolved, timeout=timeout)
            except Exception as curl_exc:
                raise FocusCtlError(f"Failed to fetch {resolved}: urllib={exc}; curl={curl_exc}") from exc
        raise FocusCtlError(f"Failed to fetch {resolved}: {exc}") from exc


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def download_and_verify(
    url: str,
    dest_path: Path,
    expected_sha256: str | None = None,
    *,
    base_url: str | None = None,
    timeout: float = 60.0,
    fallback_urls: tuple[str, ...] | list[str] = (),
) -> Path:
    candidates: list[str] = []
    for raw_url in (url, *fallback_urls):
        if not raw_url:
            continue
        resolved = _resolve_url_or_path(raw_url, base_url=base_url)
        if resolved not in candidates:
            candidates.append(resolved)

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.parent / f".{dest_path.name}.part.{os.getpid()}"
    errors: list[str] = []
    last_checksum_error: ChecksumMismatchError | None = None

    for candidate in candidates:
        req = urllib.request.Request(
            candidate,
            headers={"User-Agent": f"focus-ctl/{CTL_VERSION}"},
        )
        hasher = hashlib.sha256()
        downloaded = False
        urllib_exc: Exception | None = None
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp, tmp_path.open("wb") as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    out.write(chunk)
            digest = hasher.hexdigest().lower()
            downloaded = True
        except Exception as exc:
            urllib_exc = exc
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            if candidate.startswith(("http://", "https://")):
                try:
                    _curl_download_file(candidate, tmp_path, timeout=timeout)
                    digest = _sha256_file(tmp_path)
                    downloaded = True
                except Exception as curl_exc:
                    if tmp_path.exists():
                        tmp_path.unlink(missing_ok=True)
                    errors.append(f"{candidate}: urllib={urllib_exc}; curl={curl_exc}")
            else:
                errors.append(f"{candidate}: {urllib_exc}")

        if not downloaded:
            continue

        if expected_sha256:
            expected_clean = expected_sha256.strip().lower()
            if digest != expected_clean:
                tmp_path.unlink(missing_ok=True)
                last_checksum_error = ChecksumMismatchError(
                    f"SHA-256 mismatch for {dest_path.name}: expected {expected_clean}, got {digest}"
                )
                errors.append(f"{candidate}: {last_checksum_error}")
                continue

        os.replace(tmp_path, dest_path)
        return dest_path

    if last_checksum_error is not None and len(errors) == 1:
        raise last_checksum_error
    if last_checksum_error is not None and all("SHA-256 mismatch" in item for item in errors):
        raise last_checksum_error
    raise FocusCtlError(f"Failed to download {dest_path.name} from all sources: {' | '.join(errors)}")


def resolve_portal_base(paths: RuntimePaths, override: str | None = None) -> str:
    cfg = load_updater_config(paths)
    return (
        normalize_mirror_base(override)
        or normalize_mirror_base(os.getenv("FOCUS_NOW_PORTAL_BASE"))
        or normalize_mirror_base(os.getenv("FOCUS_NOW_MIRROR_BASE"))
        or normalize_mirror_base(cfg.get("portal_base"))
        or normalize_mirror_base(paths.portal_base)
        or DEFAULT_PORTAL_BASE
    )


def resolve_manifest_urls(
    paths: RuntimePaths,
    *,
    manifest_url: str | None = None,
    version: str | None = None,
    mirror_base: str | None = None,
) -> list[str]:
    if manifest_url:
        return [_resolve_url_or_path(manifest_url)]
    env_url = os.getenv("FOCUS_NOW_MANIFEST_URL", "").strip()
    if env_url:
        return [_resolve_url_or_path(env_url)]
    effective_portal = resolve_portal_base(paths, override=mirror_base)
    urls: list[str] = []
    if version:
        norm = normalize_version(version)
        urls.append(f"{effective_portal}/releases/v{norm}/manifest.json")
        urls.append(f"{effective_portal}/releases/latest/manifest.json")
    else:
        urls.append(f"{effective_portal}/releases/latest/manifest.json")

    deduped: list[str] = []
    for item in urls:
        if item and item not in deduped:
            deduped.append(item)
    return deduped


def resolve_manifest_url(
    paths: RuntimePaths,
    *,
    manifest_url: str | None = None,
    version: str | None = None,
    mirror_base: str | None = None,
) -> str:
    return resolve_manifest_urls(
        paths,
        manifest_url=manifest_url,
        version=version,
        mirror_base=mirror_base,
    )[0]


def fetch_manifest(manifest_url: str, timeout: float = 15.0) -> tuple[dict[str, Any], str]:
    resolved = _resolve_url_or_path(manifest_url)
    raw = fetch_bytes(resolved, timeout=timeout)
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise FocusCtlError(f"Invalid manifest JSON from {resolved}: {exc}") from exc
    if not isinstance(data, dict) or not data.get("version") or not isinstance(data.get("assets"), dict):
        raise FocusCtlError(f"Manifest missing required 'version' or 'assets' fields: {resolved}")
    # Normalize version early to fail fast on malformed manifests
    data["version"] = normalize_version(str(data["version"]))
    return data, resolved


def fetch_manifest_with_fallback(
    manifest_urls: list[str] | tuple[str, ...],
    *,
    timeout: float = 15.0,
    expected_version: str | None = None,
) -> tuple[dict[str, Any], str]:
    if not manifest_urls:
        raise FocusCtlError("No manifest URL candidates provided")
    norm_expected = normalize_version(expected_version) if expected_version else None
    if len(manifest_urls) == 1:
        data, resolved = fetch_manifest(manifest_urls[0], timeout=timeout)
        if norm_expected and data["version"] != norm_expected:
            raise FocusCtlError(
                f"Manifest at {resolved} has version {data['version']}, expected {norm_expected}"
            )
        return data, resolved

    errors: list[str] = []
    for candidate in manifest_urls:
        try:
            data, resolved = fetch_manifest(candidate, timeout=timeout)
            if norm_expected and data["version"] != norm_expected:
                errors.append(f"{resolved}: version mismatch ({data['version']} != {norm_expected})")
                continue
            return data, resolved
        except FocusCtlError as exc:
            errors.append(f"{candidate}: {exc}")
    raise FocusCtlError(f"Failed to fetch release manifest from all mirrors: {' | '.join(errors)}")


def build_asset_fallback_urls(
    paths: RuntimePaths,
    *,
    version: str,
    filename: str,
    manifest_base_url: str,
    mirror_base: str | None = None,
) -> list[str]:
    if not manifest_base_url.startswith(("http://", "https://")):
        return []
    effective_portal = resolve_portal_base(paths, override=mirror_base)
    return [f"{effective_portal}/releases/latest/{filename}"]


def select_macos_app_asset(manifest: dict[str, Any], machine_arch: str | None = None) -> dict[str, Any]:
    assets = manifest.get("assets") or {}
    macos_apps = assets.get("macos_app")
    if not isinstance(macos_apps, dict):
        raise FocusCtlError("Manifest missing assets.macos_app mapping")
    arch = (machine_arch or platform.machine() or "arm64").lower()
    if arch in {"aarch64", "arm64"}:
        candidates = ("arm64", "universal")
    elif arch in {"x86_64", "amd64"}:
        candidates = ("x86_64", "universal")
    else:
        candidates = (arch, "universal")
    for key in candidates:
        item = macos_apps.get(key)
        if isinstance(item, dict) and item.get("url"):
            return item
    raise FocusCtlError(f"No compatible macOS app asset for architecture '{arch}' in manifest")


def safe_extract_tar_gz(archive_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    with tarfile.open(archive_path, "r:*") as tar:
        for member in tar.getmembers():
            member_path = (dest_resolved / member.name).resolve()
            if not str(member_path).startswith(str(dest_resolved) + os.sep) and member_path != dest_resolved:
                raise FocusCtlError(f"Unsafe tar path detected: {member.name}")
            if member.issym() or member.islnk():
                link_target = Path(member.linkname)
                if link_target.is_absolute() or not (member_path.parent / link_target).resolve().is_relative_to(dest_resolved):
                    raise FocusCtlError(f"Unsafe absolute symlink in archive: {member.name}")
        extract_kwargs: dict[str, Any] = {}
        if sys.version_info >= (3, 12):
            extract_kwargs["filter"] = "data"
        tar.extractall(path=dest_resolved, **extract_kwargs)


def machine_arch() -> str:
    arch = platform.machine().lower()
    return {"aarch64": "arm64", "amd64": "x86_64"}.get(arch, arch)


def runtime_asset(paths: RuntimePaths, kind: str, spec: dict[str, str]) -> Path:
    """Install one pinned archive atomically. Previous versions can still serve a rollback."""
    sha = spec.get("sha256", "")
    entry = Path(spec.get("entry", ""))
    if (not re.fullmatch("[a-f0-9]{64}", sha) or not entry.parts
            or entry.is_absolute() or ".." in entry.parts):
        raise FocusCtlError(f"Invalid {kind} runtime manifest")
    target = paths.runtime_dir / f"{kind}-{sha}"
    binary = target / entry
    if not binary.exists():
        _progress_log(f"准备运行依赖 {kind}…")
        paths.runtime_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=paths.runtime_dir) as tmp:
            archive = download_and_verify(spec["url"], Path(tmp) / "archive", sha, timeout=180)
            stage = Path(tmp) / "stage"
            safe_extract_tar_gz(archive, stage)
            if not (stage / entry).exists():
                raise FocusCtlError(f"{kind} 缺少入口 {entry}")
            if kind == "doubao":
                manifest = json.loads((stage / entry.parent / "manifest.json").read_text())
                if manifest.get("target") != "darwin-arm64" or manifest.get("entrypoint") != "doubao":
                    raise FocusCtlError("豆包工作 CLI 运行包不匹配")
                if subprocess.run(["/usr/bin/codesign", "--verify", str(stage / entry)], capture_output=True).returncode:
                    raise FocusCtlError("豆包工作 CLI 签名检查未通过")
            if not target.exists():
                os.replace(stage, target)
    if kind == "wheels":
        if not binary.is_dir() or not any(binary.glob("*.whl")):
            raise FocusCtlError("离线软件包缺失")
    elif not _is_executable_file(binary):
        raise FocusCtlError(f"{kind} 运行环境不完整，请重新安装")
    return binary


def _runtime_specs(manifest: dict[str, Any], url: str) -> dict[str, dict]:
    specs = manifest["assets"].get("runtime", {}).get(machine_arch(), {})
    return {key: {**spec, "url": _resolve_url_or_path(spec["url"], url)} for key, spec in specs.items()}


def _current_runtime(paths: RuntimePaths) -> dict:
    file = paths.current_link / "runtime.json"
    return json.loads(file.read_text()) if file.exists() else {}


def _activate_runtime(paths: RuntimePaths) -> None:
    folders = [paths.runtime_dir / "bin", paths.runtime_dir / "node/bin", Path.home() / ".npm-global/bin"]
    os.environ["PATH"] = os.pathsep.join([*(str(p) for p in folders if p.is_dir()), os.getenv("PATH", "")])


def _install_native_tool(kind: str) -> tuple[bool, str]:
    paths = resolve_paths()
    item = _current_runtime(paths).get(kind)
    if not item:
        return False, "当前版本未提供该架构的运行包，请通过官方安装入口重新安装。"
    try:
        binary = runtime_asset(paths, kind, item)
        if kind == "node":
            atomic_symlink(binary.parent.parent, paths.runtime_dir / "node")
        else:
            atomic_symlink(binary, paths.runtime_dir / "bin" / binary.name)
        _activate_runtime(paths)
        return True, "installed"
    except (FocusCtlError, OSError, tarfile.TarError, ValueError, subprocess.TimeoutExpired) as exc:
        return False, f"{kind} 安装失败，请检查网络连接后重试。{type(exc).__name__}"


def _ensure_node_for_wrappers() -> None:
    # Native CLI packages need no npm. Retain existing npm-based user installations.
    if shutil.which("node"):
        return
    for name in ("lark-cli", "doubao"):
        path = find_executable(name, (f"~/.npm-global/bin/{name}", f"/opt/homebrew/bin/{name}", f"/usr/local/bin/{name}"))
        if not path:
            continue
        with open(path, "rb") as stream:
            if b"node" in stream.readline(96) and Path(path).resolve().suffix in {".js", ".cjs", ".mjs"}:
                ok, msg = _install_native_tool("node")
                if not ok:
                    raise FocusCtlError(msg)
                return


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as f:
        f.write(text)
    os.replace(f.name, path)


def _copy_atomic(source: Path, target: Path, mode: int = 0o600) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
        tmp = Path(f.name)
        f.write(source.read_bytes())
    try:
        tmp.chmod(mode)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def sync_install_tools(paths: RuntimePaths) -> None:
    """Sync only files authenticated by the activated release, never the staging directory."""
    release = paths.current_link
    if not (release / "manifest.json").exists():
        return
    assets = json.loads((release / "manifest.json").read_text())["assets"]
    for key, name in (("shim", "focus-ctl"), ("skill", "SKILL.md")):
        if key not in assets:
            continue
        source = release / name
        if _sha256_file(source) != assets[key].get("sha256"):
            raise ChecksumMismatchError(f"Cached {name} checksum mismatch")
        if key == "shim":
            _copy_atomic(source, paths.bin_dir / name, 0o755)
        elif os.getenv("FOCUS_NOW_SKIP_LOCAL_SKILL") != "1" and paths.home == (Path.home() / ".focus-now").resolve():
            for folder in (".agents", ".codex", ".claude"):
                root = Path.home() / folder / "skills"
                if folder == ".agents" or root.is_dir():
                    _copy_atomic(source, root / "focus-now-setup" / name)


def stage_release(
    paths: RuntimePaths,
    manifest: dict[str, Any],
    manifest_base_url: str,
    *,
    force: bool = False,
) -> tuple[Path, Path | None]:
    """Download, verify, and prepare a complete isolated release directory without switching `current`."""
    version = normalize_version(str(manifest["version"]))
    release_dir = paths.releases_dir / f"v{version}"
    assets = manifest["assets"]
    ctl_info = assets.get("focus_ctl") if isinstance(assets.get("focus_ctl"), dict) else None
    if manifest.get("schema_version") == 2:
        for key in ("backend_wheel", "macos_app", "focus_ctl", "shim", "skill"):
            item = select_macos_app_asset(manifest) if key == "macos_app" else assets.get(key)
            if not item or not re.fullmatch(r"[0-9a-f]{64}", item.get("sha256", "")):
                raise FocusCtlError(f"Missing or invalid {key} checksum")
            if item.get("filename") and Path(item["filename"]).name != item["filename"]:
                raise FocusCtlError(f"Invalid asset name for {key}")
    if release_dir.exists() and (release_dir / "VERSION").exists() and not force:
        # The last auto-update may have staged everything but deferred the switch.
        # Only install cached updater code if the current manifest authenticates its contents.
        if ctl_info and ctl_info.get("sha256"):
            cached = release_dir / "focus_ctl.py"
            if not cached.is_file() or hashlib.sha256(cached.read_bytes()).hexdigest() != str(
                ctl_info["sha256"]
            ).strip().lower():
                raise ChecksumMismatchError("Cached focus_ctl.py is missing or differs from the release manifest")
            # v0.1.17 can have staged a v2 release without its new auxiliary files.
            if manifest.get("schema_version") == 2:
                for key, name in (("shim", "focus-ctl"), ("skill", "SKILL.md")):
                    item = assets[key]
                    local = release_dir / name
                    if not local.is_file() or _sha256_file(local) != item["sha256"]:
                        download_and_verify(item["url"], local, item["sha256"], base_url=manifest_base_url)
                _write_private(release_dir / "manifest.json", json.dumps(manifest))
                _write_private(release_dir / "runtime.json", json.dumps(_runtime_specs(manifest, manifest_base_url)))
            return release_dir, cached
        return release_dir, None

    wheel_info = assets.get("backend_wheel")
    if not isinstance(wheel_info, dict) or not wheel_info.get("url"):
        raise FocusCtlError("Manifest missing assets.backend_wheel")
    app_info = select_macos_app_asset(manifest)

    staging_dir = paths.releases_dir / f".staging-v{version}-{os.getpid()}"
    if staging_dir.exists():
        shutil.rmtree(staging_dir, ignore_errors=True)
    staging_dir.mkdir(parents=True, exist_ok=True)

    staged_ctl_path: Path | None = None
    try:
        downloads_dir = staging_dir / "_downloads"
        wheel_name = str(wheel_info.get("filename") or f"focus_now-{version}-py3-none-any.whl")
        wheel_path = download_and_verify(
            str(wheel_info["url"]),
            downloads_dir / wheel_name,
            wheel_info.get("sha256"),
            base_url=manifest_base_url,
            fallback_urls=build_asset_fallback_urls(
                paths,
                version=version,
                filename=wheel_name,
                manifest_base_url=manifest_base_url,
            ),
        )

        app_archive_name = str(app_info.get("filename") or f"FocusNow-{version}-macos.tar.gz")
        app_archive_path = download_and_verify(
            str(app_info["url"]),
            downloads_dir / app_archive_name,
            app_info.get("sha256"),
            base_url=manifest_base_url,
            fallback_urls=build_asset_fallback_urls(
                paths,
                version=version,
                filename=app_archive_name,
                manifest_base_url=manifest_base_url,
            ),
        )

        if ctl_info and ctl_info.get("url"):
            ctl_name = str(ctl_info.get("filename") or "focus_ctl.py")
            staged_ctl_path = download_and_verify(
                str(ctl_info["url"]),
                staging_dir / "focus_ctl.py",
                ctl_info.get("sha256"),
                base_url=manifest_base_url,
                fallback_urls=build_asset_fallback_urls(
                    paths,
                    version=version,
                    filename=ctl_name,
                    manifest_base_url=manifest_base_url,
                ),
            )

        for key, filename in (("shim", "focus-ctl"), ("skill", "SKILL.md")):
            if key in assets:
                item = assets[key]
                if not item.get("sha256"):
                    raise FocusCtlError(f"Missing {key} checksum")
                download_and_verify(item["url"], staging_dir / filename, item["sha256"], base_url=manifest_base_url)

        specs = _runtime_specs(manifest, manifest_base_url)
        if not {"python", "uv", "wheels"}.issubset(specs):
            raise FocusCtlError("缺少离线运行环境清单，请使用新版安装入口。")
        (staging_dir / "runtime.json").write_text(json.dumps(specs))
        py = runtime_asset(paths, "python", specs["python"])
        uv = runtime_asset(paths, "uv", specs["uv"])
        wheels = runtime_asset(paths, "wheels", specs["wheels"])
        atomic_symlink(uv, paths.runtime_dir / "bin/uv")
        venv_dir = staging_dir / "backend/.venv"
        venv_dir.parent.mkdir(parents=True, exist_ok=True)
        # No user index, shared package cache or implicit interpreter download on the target Mac.
        base = [str(uv), "--no-config", "--offline", "--no-python-downloads", "--no-cache"]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("UV_", "PIP_", "PYTHON"))}
        for command in (
            ["venv", "--relocatable", "--python", str(py), str(venv_dir)],
            ["pip", "install", "--no-index", "--only-binary", ":all:", "--find-links", str(wheels),
             "--python", str(venv_dir / "bin/python"), str(wheel_path)],
        ):
            res = subprocess.run([*base, *command], env=env, text=True, capture_output=True, timeout=120)
            if res.returncode:
                raise FocusCtlError(f"离线创建环境失败 {res.stderr[-500:]}")
        if not (venv_dir / "bin/focus-serve").is_file():
            raise FocusCtlError("离线安装未生成服务入口")

        # Unpack FocusNow.app
        safe_extract_tar_gz(app_archive_path, staging_dir)
        app_bundle = staging_dir / "FocusNow.app"
        if not app_bundle.is_dir():
            nested = list(staging_dir.rglob("FocusNow.app"))
            if nested:
                shutil.move(str(nested[0]), str(app_bundle))
        app_exec = app_bundle / "Contents" / "MacOS" / "FocusNowApp"
        if not app_exec.is_file():
            raise FocusCtlError(f"Unpacked archive missing FocusNow.app executable at {app_exec}")
        app_exec.chmod(0o755)

        if platform.system() == "Darwin":
            subprocess.run(["xattr", "-dr", "com.apple.quarantine", str(app_bundle)], capture_output=True)
            verify_sig = subprocess.run(["codesign", "--verify", "--deep", str(app_bundle)], capture_output=True)
            if verify_sig.returncode != 0:
                subprocess.run(
                    ["codesign", "--force", "--deep", "--sign", "-", str(app_bundle)],
                    capture_output=True,
                )

        # Clean transient downloads before finalizing release dir
        shutil.rmtree(downloads_dir, ignore_errors=True)
        (staging_dir / "VERSION").write_text(f"{version}\n", encoding="utf-8")
        (staging_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # Keep dedicated runtime python link pointing to uv's underlying base Python (outside releases/)
        base_py = _resolve_base_python(venv_dir / "bin" / "python")
        if base_py is not None:
            atomic_symlink(base_py, paths.runtime_dir / "python")

        if release_dir.exists():
            shutil.rmtree(release_dir)
        os.replace(staging_dir, release_dir)

        final_ctl = (release_dir / "focus_ctl.py") if staged_ctl_path is not None else None
        return release_dir, final_ctl
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise


def _resolve_base_python(venv_python: Path) -> Path | None:
    try:
        res = subprocess.run(
            [str(venv_python), "-c", "import sys, pathlib; print(pathlib.Path(sys._base_executable).resolve())"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode == 0:
            cand = Path(res.stdout.strip())
            if cand.is_file():
                return cand
    except Exception:
        pass
    return None


def http_get_json(url: str, timeout: float = 2.0) -> dict[str, Any] | None:
    req = urllib.request.Request(url, headers={"User-Agent": f"focus-ctl/{CTL_VERSION}"})
    try:
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def http_post_json(url: str, payload: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": f"focus-ctl/{CTL_VERSION}",
        },
        method="POST",
    )
    try:
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise FocusCtlError(f"POST {url} failed (HTTP {exc.code}): {detail}") from exc
    except Exception as exc:
        raise FocusCtlError(f"POST {url} failed: {exc}") from exc


def wait_for_health(
    url: str,
    *,
    expected_version: str | None = None,
    version_key: str = "version",
    timeout_seconds: float = DEFAULT_HEALTH_TIMEOUT,
    poll_interval: float = 0.4,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    last_snapshot: dict[str, Any] | None = None
    norm_expected = normalize_version(expected_version) if expected_version else None

    while time.monotonic() < deadline:
        snap = http_get_json(url, timeout=1.5)
        if snap is not None:
            # Timeouts are persisted in updater logs. Never copy the full health payload.
            last_snapshot = {"ok": snap.get("ok") is True, version_key: snap.get(version_key)}
            if snap.get("ok") is True:
                if norm_expected is None:
                    return snap
                actual_raw = str(snap.get(version_key) or "").strip()
                try:
                    if actual_raw and normalize_version(actual_raw) == norm_expected:
                        return snap
                except FocusCtlError:
                    pass
        time.sleep(poll_interval)

    raise FocusCtlError(
        f"Health check timed out for {url} (expected {version_key}={norm_expected}, last={last_snapshot})"
    )


def _plist_path(paths: RuntimePaths, label: str) -> Path:
    return paths.launchagents_dir / f"{label}.plist"


def build_launchagent_plists(paths: RuntimePaths) -> dict[str, dict[str, Any]]:
    resolved_lark, _ = resolve_lark_cli_bin()
    runtime_path = discover_runtime_path(resolved_lark_cli=resolved_lark)
    updater_cfg = load_updater_config(paths)
    interval = max(300, int(updater_cfg.get("interval_seconds", DEFAULT_UPDATE_INTERVAL_SECONDS)))

    backend_args = [
        str(paths.current_link / "backend" / ".venv" / "bin" / "python"),
        "-m",
        "focus_now.cli.serve",
        "--host",
        paths.backend_host,
        "--port",
        str(paths.backend_port),
        "--config-dir",
        str(paths.config_dir),
    ]
    if os.getenv("FOCUS_NOW_NO_FEISHU_POLL", "").strip().lower() in {"1", "true", "yes"}:
        backend_args.append("--no-feishu-poll")

    backend_env: dict[str, str] = {
        "PATH": runtime_path,
        "FOCUS_NOW_HOME": str(paths.home),
        "PYTHONUNBUFFERED": "1",
        "LARKSUITE_CLI_NO_UPDATE_NOTIFIER": "1",
        "LARKSUITE_CLI_NO_SKILLS_NOTIFIER": "1",
    }
    if resolved_lark:
        backend_env["FOCUS_NOW_LARK_CLI_BIN"] = resolved_lark

    backend_plist = {
        "Label": BACKEND_LABEL,
        "ProgramArguments": backend_args,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 2,
        "StandardOutPath": str(paths.data_dir / "backend.stdout.log"),
        "StandardErrorPath": str(paths.data_dir / "backend.stderr.log"),
        "EnvironmentVariables": backend_env,
    }

    client_plist = {
        "Label": CLIENT_LABEL,
        "ProgramArguments": [
            str(paths.current_link / "FocusNow.app" / "Contents" / "MacOS" / "FocusNowApp"),
        ],
        "RunAtLoad": True,
        "KeepAlive": False,
        "StandardOutPath": str(paths.data_dir / "client.stdout.log"),
        "StandardErrorPath": str(paths.data_dir / "client.stderr.log"),
        "EnvironmentVariables": {
            "PATH": runtime_path,
            "FOCUS_NOW_HOME": str(paths.home),
            "FOCUS_NOW_WS_URL": paths.backend_ws_url,
            "FOCUS_NOW_DEBUG_PORT": str(paths.client_port),
        },
    }

    portal_base = resolve_portal_base(paths)
    updater_env: dict[str, str] = {
        "PATH": runtime_path,
        "FOCUS_NOW_HOME": str(paths.home),
        "FOCUS_NOW_PORTAL_BASE": portal_base,
    }

    updater_plist = {
        "Label": UPDATER_LABEL,
        "ProgramArguments": [
            str(paths.bin_dir / "focus-ctl"),
            "update",
            "--auto",
        ],
        "RunAtLoad": False,
        "StartInterval": interval,
        "StandardOutPath": str(paths.data_dir / "updater.stdout.log"),
        "StandardErrorPath": str(paths.data_dir / "updater.stderr.log"),
        "EnvironmentVariables": updater_env,
    }

    return {
        BACKEND_LABEL: backend_plist,
        CLIENT_LABEL: client_plist,
        UPDATER_LABEL: updater_plist,
    }


def write_launchagent_plists(paths: RuntimePaths) -> list[Path]:
    paths.launchagents_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for label, payload in build_launchagent_plists(paths).items():
        target = _plist_path(paths, label)
        if label == UPDATER_LABEL and not load_updater_config(paths)["enabled"]:
            target.unlink(missing_ok=True)
            continue
        with target.open("wb") as fh:
            plistlib.dump(payload, fh, fmt=plistlib.FMT_XML)
        written.append(target)
    return written


def _launchctl_domain() -> str:
    return f"gui/{os.getuid()}"


def _launchagents_installed(paths: RuntimePaths) -> bool:
    return _plist_path(paths, BACKEND_LABEL).exists()


def _launchctl_is_loaded(label: str) -> bool:
    res = subprocess.run(
        ["launchctl", "print", f"{_launchctl_domain()}/{label}"],
        capture_output=True,
        text=True,
    )
    return res.returncode == 0


def _launchctl_bootout(label: str, *, wait_timeout: float = 4.0) -> None:
    subprocess.run(
        ["launchctl", "bootout", f"{_launchctl_domain()}/{label}"],
        capture_output=True,
        text=True,
    )
    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        if not _launchctl_is_loaded(label):
            return
        time.sleep(0.1)


def _launchctl_bootstrap_and_kickstart(
    plist_file: Path,
    label: str,
    *,
    kickstart: bool = True,
    reload_plist: bool = False,
) -> None:
    domain = _launchctl_domain()
    if reload_plist and _launchctl_is_loaded(label):
        _launchctl_bootout(label)

    was_loaded = _launchctl_is_loaded(label)
    if not was_loaded:
        last_err = ""
        for attempt in range(3):
            res = subprocess.run(
                ["launchctl", "bootstrap", domain, str(plist_file)],
                capture_output=True,
                text=True,
            )
            if res.returncode == 0:
                return
            last_err = res.stderr.strip() or res.stdout.strip() or f"exit={res.returncode}"
            time.sleep(0.3 * (attempt + 1))
        raise FocusCtlError(f"launchctl bootstrap failed for {label}: {last_err}")

    if kickstart:
        res = subprocess.run(
            ["launchctl", "kickstart", "-k", f"{domain}/{label}"],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            err = res.stderr.strip() or res.stdout.strip() or f"exit={res.returncode}"
            raise FocusCtlError(f"launchctl kickstart failed for {label}: {err}")


def _read_direct_pids(paths: RuntimePaths) -> dict[str, int]:
    if not paths.pids_file.exists():
        return {}
    try:
        raw = json.loads(paths.pids_file.read_text(encoding="utf-8"))
        return {k: int(v) for k, v in raw.items() if isinstance(v, int)} if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _write_direct_pids(paths: RuntimePaths, pids: dict[str, int]) -> None:
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    paths.pids_file.write_text(json.dumps(pids, indent=2) + "\n", encoding="utf-8")


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _stop_pid(pid: int | None, timeout: float = 5.0) -> None:
    if not _pid_alive(pid):
        return
    assert pid is not None
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def start_services(
    paths: RuntimePaths,
    *,
    use_launchagents: bool | None = None,
    start_client: bool = True,
    verify_version: str | None = None,
) -> dict[str, Any]:
    if not paths.current_link.exists():
        raise FocusCtlError(f"Focus-Now is not installed under {paths.home}. Run 'focus-ctl install' first.")

    skip_client_env = os.getenv("FOCUS_NOW_SKIP_CLIENT_LAUNCH", "").strip().lower() in {"1", "true", "yes"}
    should_start_client = start_client and not skip_client_env
    launchd_mode = (
        use_launchagents
        if use_launchagents is not None
        else (platform.system() == "Darwin" and _launchagents_installed(paths))
    )

    if launchd_mode:
        write_launchagent_plists(paths)
        _launchctl_bootstrap_and_kickstart(
            _plist_path(paths, BACKEND_LABEL),
            BACKEND_LABEL,
            kickstart=True,
            reload_plist=True,
        )
        # Auto-update runs inside this very job. Booting it out would kill the switch
        # after restarting only the backend, before the client and rollback guard.
        if load_updater_config(paths)["enabled"]:
            _launchctl_bootstrap_and_kickstart(
                _plist_path(paths, UPDATER_LABEL), UPDATER_LABEL, kickstart=False, reload_plist=False
            )
        elif _launchctl_is_loaded(UPDATER_LABEL):
            _launchctl_bootout(UPDATER_LABEL)
        if should_start_client:
            _launchctl_bootstrap_and_kickstart(
                _plist_path(paths, CLIENT_LABEL),
                CLIENT_LABEL,
                kickstart=True,
                reload_plist=True,
            )
    else:
        stop_services(paths, use_launchagents=False)
        resolved_lark, _ = resolve_lark_cli_bin()
        env = os.environ.copy()
        env["PATH"] = discover_runtime_path(resolved_lark_cli=resolved_lark)
        env["FOCUS_NOW_HOME"] = str(paths.home)
        env["PYTHONUNBUFFERED"] = "1"
        if resolved_lark:
            env["FOCUS_NOW_LARK_CLI_BIN"] = resolved_lark

        backend_cmd = [
            str(paths.current_link / "backend" / ".venv" / "bin" / "python"),
            "-m",
            "focus_now.cli.serve",
            "--host",
            paths.backend_host,
            "--port",
            str(paths.backend_port),
            "--config-dir",
            str(paths.config_dir),
        ]
        if os.getenv("FOCUS_NOW_NO_FEISHU_POLL", "").strip().lower() in {"1", "true", "yes"}:
            backend_cmd.append("--no-feishu-poll")

        backend_log = (paths.data_dir / "backend.stdout.log").open("ab")
        backend_proc = subprocess.Popen(
            backend_cmd,
            stdout=backend_log,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
        backend_log.close()

        pids: dict[str, int] = {"backend_pid": backend_proc.pid}
        if should_start_client:
            client_env = env.copy()
            client_env["FOCUS_NOW_WS_URL"] = paths.backend_ws_url
            client_env["FOCUS_NOW_DEBUG_PORT"] = str(paths.client_port)
            client_log = (paths.data_dir / "client.stdout.log").open("ab")
            client_proc = subprocess.Popen(
                [str(paths.current_link / "FocusNow.app" / "Contents" / "MacOS" / "FocusNowApp")],
                stdout=client_log,
                stderr=subprocess.STDOUT,
                env=client_env,
                start_new_session=True,
            )
            client_log.close()
            pids["client_pid"] = client_proc.pid

        _write_direct_pids(paths, pids)

    health_timeout = float(os.getenv("FOCUS_NOW_HEALTH_TIMEOUT_SECONDS", str(DEFAULT_HEALTH_TIMEOUT)))
    backend_health = wait_for_health(
        paths.backend_health_url,
        expected_version=verify_version,
        version_key="version",
        timeout_seconds=health_timeout,
    )
    client_health: dict[str, Any] | None = None
    if should_start_client:
        client_health = wait_for_health(
            paths.client_health_url,
            expected_version=verify_version,
            version_key="app_version",
            timeout_seconds=health_timeout,
        )
    return {
        "backend": backend_health,
        "client": client_health,
        "launchd_mode": launchd_mode,
    }


def stop_services(paths: RuntimePaths, *, use_launchagents: bool | None = None) -> None:
    launchd_mode = (
        use_launchagents
        if use_launchagents is not None
        else (platform.system() == "Darwin" and _launchagents_installed(paths))
    )
    if launchd_mode:
        for label in (CLIENT_LABEL, BACKEND_LABEL):
            _launchctl_bootout(label)
    pids = _read_direct_pids(paths)
    _stop_pid(pids.get("client_pid"))
    _stop_pid(pids.get("backend_pid"))
    if paths.pids_file.exists():
        paths.pids_file.unlink(missing_ok=True)


def prune_old_releases(
    paths: RuntimePaths, *, keep: int = DEFAULT_KEEP_RELEASES, previous: Path | None = None,
) -> list[str]:
    keep = max(2, keep)
    releases = list_cached_releases(paths)
    # Version order alone can prefer a deferred download to the last working release.
    protected = {path.resolve() for path in (paths.current_link, previous) if path and path.exists()}
    releases.sort(key=lambda item: item[1].resolve() not in protected)
    removed: list[str] = []
    for version, rel_path in releases[keep:]:
        shutil.rmtree(rel_path, ignore_errors=True)
        removed.append(version)
    return removed


def _self_update_ctl(paths: RuntimePaths, staged_ctl_py: Path | None) -> Path | None:
    if staged_ctl_py is None or not staged_ctl_py.is_file():
        return None
    target = paths.bin_dir / "focus_ctl.py"
    backup = paths.bin_dir / "focus_ctl.py.prev"
    paths.bin_dir.mkdir(parents=True, exist_ok=True)
    if target.exists():
        shutil.copy2(target, backup)
    tmp_dest = paths.bin_dir / f".focus_ctl.py.tmp.{os.getpid()}"
    shutil.copy2(staged_ctl_py, tmp_dest)
    tmp_dest.chmod(0o755)
    os.replace(tmp_dest, target)
    return backup if backup.exists() else None


def _restore_ctl_backup(paths: RuntimePaths, backup: Path | None) -> None:
    if backup is None or not backup.exists():
        return
    target = paths.bin_dir / "focus_ctl.py"
    os.replace(backup, target)


def _restore_previous_release(
    paths: RuntimePaths,
    previous: Path | None,
    version: str | None,
    *,
    use_launchagents: bool | None,
    start_client: bool,
    ctl_backup: Path | None = None,
) -> str | None:
    """Restore the original link and updater. Return an error if services did not recover."""
    if previous is None or not previous.exists():
        return "no previous release available"
    try:
        atomic_symlink(previous, paths.current_link)
        _restore_ctl_backup(paths, ctl_backup)
        sync_install_tools(paths)
        start_services(
            paths, use_launchagents=use_launchagents, start_client=start_client, verify_version=version
        )
    except Exception as exc:
        return str(exc) or type(exc).__name__
    return None


def _inspect_lark_cli_auth(lark_bin: str) -> dict[str, Any]:
    env = os.environ.copy()
    env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
    try:
        res = subprocess.run(
            [lark_bin, "auth", "status", "--json"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        raw = res.stdout.strip()
        data = json.loads(raw) if raw else {}
    except Exception as exc:
        return {
            "installed": True,
            "path": lark_bin,
            "user_ready": False,
            "open_id": None,
            "user_name": None,
            "missing_scopes": list(REQUIRED_FEISHU_IM_SCOPES),
            "error": str(exc),
        }

    identities = data.get("identities") if isinstance(data, dict) else None
    user_info = identities.get("user") if isinstance(identities, dict) else data
    if not isinstance(user_info, dict):
        user_info = {}

    open_id = str(user_info.get("openId") or user_info.get("open_id") or "").strip() or None
    user_name = str(user_info.get("userName") or user_info.get("user_name") or "").strip() or None
    status_str = str(user_info.get("status") or "").lower()
    token_status = str(user_info.get("tokenStatus") or user_info.get("token_status") or "").lower()
    raw_scopes = user_info.get("scope") or user_info.get("scopes") or []
    if isinstance(raw_scopes, str):
        granted_scopes = set(raw_scopes.replace(",", " ").split())
    elif isinstance(raw_scopes, list):
        granted_scopes = {str(s).strip() for s in raw_scopes if str(s).strip()}
    else:
        granted_scopes = set()

    missing_scopes = [s for s in REQUIRED_FEISHU_IM_SCOPES if s not in granted_scopes]
    user_ready = bool(
        res.returncode == 0 and data.get("ok") is not False and open_id
        and status_str not in {"missing", "expired", "revoked"}
        and token_status not in {"expired", "invalid", "missing"}
        and not missing_scopes
    )
    return {
        "installed": True,
        "path": lark_bin,
        "user_ready": user_ready,
        "open_id": open_id,
        "user_name": user_name,
        "status": status_str or None,
        "token_status": token_status or None,
        "missing_scopes": missing_scopes,
        "error": None,
    }


def probe_lark_cli() -> dict[str, Any]:
    """Locate auth-capable `@larksuite/cli`, skipping restricted host binaries without `auth`."""
    candidates = discover_lark_cli_candidates()
    auth_capable: list[str] = []
    shadowed: list[str] = []

    env_override = os.getenv("FOCUS_NOW_LARK_CLI_BIN", "").strip()
    if env_override and _is_executable_file(Path(env_override).expanduser()):
        report = _inspect_lark_cli_auth(str(Path(env_override).expanduser()))
        report["shadowed_binaries"] = []
        return report

    for cand in candidates:
        if _lark_cli_supports_auth(cand):
            auth_capable.append(cand)
        else:
            shadowed.append(cand)

    if not auth_capable:
        err = (
            "Only restricted lark-cli binary without 'auth' subcommand found; install @larksuite/cli"
            if shadowed
            else "lark-cli not found on PATH"
        )
        return {
            "installed": False,
            "path": None,
            "user_ready": False,
            "open_id": None,
            "user_name": None,
            "missing_scopes": list(REQUIRED_FEISHU_IM_SCOPES),
            "shadowed_binaries": shadowed,
            "error": err,
        }

    best_report: dict[str, Any] | None = None
    for lark_bin in auth_capable:
        report = _inspect_lark_cli_auth(lark_bin)
        if report["user_ready"]:
            report["shadowed_binaries"] = shadowed
            return report
        if best_report is None or (report.get("open_id") and not best_report.get("open_id")):
            best_report = report

    assert best_report is not None
    best_report["shadowed_binaries"] = shadowed
    return best_report


def probe_traex_cli() -> dict[str, Any]:
    traex_bin = find_executable(
        "traex",
        ("~/.local/bin/traex", "/opt/homebrew/bin/traex", "/usr/local/bin/traex"),
    )
    if not traex_bin:
        traex_bin = find_executable("traecli", ("~/.local/bin/traecli", "/opt/homebrew/bin/traecli"))
    if not traex_bin:
        return {
            "installed": False,
            "ready": False,
            "path": None,
            "status": "not_installed",
        }
    try:
        res = subprocess.run(
            [traex_bin, "login", "status"],
            cwd=tempfile.gettempdir(),
            capture_output=True,
            text=True,
            timeout=8,
        )
        raw_out = (res.stdout or res.stderr or "").strip()
        lowered = raw_out.lower()
        ready = res.returncode == 0 and "logged in" in lowered and "not logged in" not in lowered
        return {
            "installed": True,
            "ready": ready,
            "path": traex_bin,
            "status": raw_out or ("logged_in" if ready else "not_logged_in"),
        }
    except Exception as exc:
        return {
            "installed": True,
            "ready": False,
            "path": traex_bin,
            "status": f"probe_error: {exc}",
        }


def probe_doubao_cli() -> dict[str, Any]:
    extra_bins: list[str] = [
        "~/.npm-global/bin/doubao",
        "~/.local/bin/doubao",
        "/opt/homebrew/bin/doubao",
        "/usr/local/bin/doubao",
    ]
    nvm_root = Path.home() / ".nvm" / "versions" / "node"
    if nvm_root.is_dir():
        for node_bin in sorted(nvm_root.glob("*/bin/doubao"), reverse=True)[:2]:
            extra_bins.append(str(node_bin))

    doubao_bin = find_executable("doubao", tuple(extra_bins))
    if not doubao_bin:
        return {
            "installed": False,
            "ready": False,
            "path": None,
            "status": "not_installed",
        }
    try:
        res = subprocess.run(
            [doubao_bin, "auth", "status", "--verify"],
            cwd=tempfile.gettempdir(),
            capture_output=True,
            text=True,
            timeout=10,
        )
        raw_out = (res.stdout or res.stderr or "").strip()
        lowered = raw_out.lower()
        ready = (
            res.returncode == 0
            and "login_required" not in lowered
            and "auth_unavailable" not in lowered
            and "未登录" not in raw_out
            and "not logged in" not in lowered
        )
        first_line = raw_out.splitlines()[0].strip() if raw_out else ""
        return {
            "installed": True,
            "ready": ready,
            "path": doubao_bin,
            "status": "logged_in" if ready else (first_line or "not_logged_in"),
        }
    except Exception as exc:
        return {
            "installed": True,
            "ready": False,
            "path": doubao_bin,
            "status": f"probe_error: {exc}",
        }


def init_default_configs(
    paths: RuntimePaths,
    *,
    user_name: str | None = None,
    open_id: str | None = None,
    llm_provider: str = "auto",
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    force: bool = False,
    update_identity: bool = False,
    update_llm: bool = False,
) -> dict[str, str]:
    """Idempotently initialize neutral YAML configs under ~/.focus-now/config without clobbering user files."""
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, str] = {}

    if not user_name or not open_id:
        lark_info = probe_lark_cli()
        user_name = user_name or lark_info.get("user_name") or "同事"
        open_id = open_id or lark_info.get("open_id") or ""

    profile_path = paths.config_dir / "profile.yaml"
    if force or not profile_path.exists():
        profile_yaml = "\n".join(
            [
                "# Focus-Now 个人长期关注画像（通用默认模板，随时可通过 AI Skill 定制）",
                f"user_name: {json.dumps(user_name, ensure_ascii=False)}",
                f"feishu_open_id: {json.dumps(open_id, ensure_ascii=False)}",
                'role: "研发 / 产品 / 业务协作人员，日常关注核心项目交付、紧急线上问题与直接指派给我的关键事项"',
                "",
                "core_projects:",
                '  - "当前负责的核心项目与日常重点需求"',
                "",
                "kpis_and_focus:",
                '  - "核心线上问题与阻塞事项及时响应"',
                '  - "直属主管或核心合作方明确需要我推进、拍板或审批的事项"',
                "",
                "watched_topics:",
                '  - "线上告警 / P0 故障 / 紧急回滚 / 事故排查"',
                '  - "发布阻塞 / 审批卡点 / 明确需要我尽快处理的任务"',
                '  - "点名 @我 或私聊直接找我确认/决策的事项"',
                "",
                "ignored_topics:",
                '  - "午饭/奶茶拼单、团建闲聊、表情包互动"',
                '  - "常规考勤打卡、福利通知、全员宣传播报"',
                '  - "与我无关的群内纯背景转发或他人自行推进中的讨论"',
                "",
                "extra_instructions: >",
                "  如果消息只是礼貌性回复（如“收到”“好的”“辛苦了”“+1”），或群里未点名 @我 且无需我采取动作的背景同步，请静默放过，不要打断我。",
                "",
            ]
        )
        profile_path.write_text(profile_yaml, encoding="utf-8")
        written["profile.yaml"] = "created"
    elif update_identity:
        text = profile_path.read_text(encoding="utf-8")
        text = re.sub(
            r"(?m)^user_name:.*$",
            f"user_name: {json.dumps(user_name, ensure_ascii=False)}",
            text,
        )
        text = re.sub(
            r"(?m)^feishu_open_id:.*$",
            f"feishu_open_id: {json.dumps(open_id, ensure_ascii=False)}",
            text,
        )
        profile_path.write_text(text, encoding="utf-8")
        written["profile.yaml"] = "identity_updated"
    else:
        written["profile.yaml"] = "preserved"

    rules_path = paths.config_dir / "rules.yaml"
    if force or not rules_path.exists():
        rules_yaml = "\n".join(
            [
                "# Focus-Now Stage 1 确定性规则（通用默认模板）",
                "core_group_mention_pass: true",
                "vip_senders: []",
                "muted_bots:",
                '  - "考勤小助手"',
                '  - "打卡提醒"',
                "chat_rules: []",
                "keyword_rules:",
                '  - pattern: "P0"',
                "    is_regex: false",
                '    action: "allow"',
                '    priority: "P0"',
                '  - pattern: "(FATAL|线上故障|全站不可用|紧急回滚)"',
                "    is_regex: true",
                '    action: "allow"',
                '    priority: "P0"',
                "",
            ]
        )
        rules_path.write_text(rules_yaml, encoding="utf-8")
        written["rules.yaml"] = "created"
    else:
        written["rules.yaml"] = "preserved"

    focus_state_path = paths.config_dir / "focus_state.yaml"
    if force or not focus_state_path.exists():
        focus_state_path.write_text('mode: "normal"\ncurrent_task: null\n', encoding="utf-8")
        written["focus_state.yaml"] = "created"
    else:
        written["focus_state.yaml"] = "preserved"

    llm_path = paths.config_dir / "llm.yaml"
    if force or update_llm or not llm_path.exists():
        chosen_provider = llm_provider.strip().lower()
        if chosen_provider == "auto":
            doubao_probe = probe_doubao_cli()
            if doubao_probe["installed"] and doubao_probe.get("ready"):
                chosen_provider = "doubao"
            else:
                traex_probe = probe_traex_cli()
                chosen_provider = (
                    "traex" if (traex_probe["installed"] and traex_probe.get("ready")) else "deepseek"
                )

        if chosen_provider in {"traex", "traecli"}:
            llm_yaml = "\n".join(
                [
                    "# Stage 2 AI Judge 配置（本机 traex CLI，免 API Key）",
                    'provider: "traex"',
                    f"model: {json.dumps(model or 'Seed-2.1-Turbo', ensure_ascii=False)}",
                    'cli_bin: "traex"',
                    'cli_backend_variant: "standard"',
                    'cli_reasoning_effort: "minimal"',
                    "timeout_seconds: 30.0",
                    "max_retries: 1",
                    'structured_mode: "json_schema"',
                    "",
                ]
            )
        elif chosen_provider in {"doubao", "doubao-cli", "doubao_cli"}:
            llm_yaml = "\n".join(
                [
                    "# Stage 2 AI Judge 配置（本机豆包工作 CLI，免 API Key）",
                    'provider: "doubao"',
                    f"model: {json.dumps(model or 'Doubao 2.1 Turbo', ensure_ascii=False)}",
                    'cli_bin: "doubao"',
                    'cli_reasoning_effort: "low"',
                    "timeout_seconds: 30.0",
                    "max_retries: 1",
                    'structured_mode: "json_object"',
                    "",
                ]
            )
        else:
            llm_yaml = "\n".join(
                [
                    "# Stage 2 AI Judge 配置（OpenAI 兼容 HTTP 接口）",
                    f"provider: {json.dumps(chosen_provider, ensure_ascii=False)}",
                    f"base_url: {json.dumps(base_url or 'https://api.deepseek.com/v1', ensure_ascii=False)}",
                    f"api_key: {json.dumps(api_key or '', ensure_ascii=False)}",
                    f"model: {json.dumps(model or 'deepseek-flash', ensure_ascii=False)}",
                    "timeout_seconds: 18.0",
                    "max_tokens: 1536",
                    "max_retries: 1",
                    'structured_mode: "auto"',
                    "",
                ]
            )
        _write_private(llm_path, llm_yaml)
        written["llm.yaml"] = "created"
    else:
        written["llm.yaml"] = "preserved"

    if force or not paths.updater_config_file.exists():
        save_updater_config(paths, load_updater_config(paths))
        written["updater.yaml"] = "created"
    else:
        written["updater.yaml"] = "preserved"

    return written


def _args_portal_base(args: argparse.Namespace) -> str | None:
    return (
        normalize_mirror_base(getattr(args, "portal_base", None))
        or normalize_mirror_base(getattr(args, "mirror_base", None))
    )


def _install_release(
    paths: RuntimePaths,
    *,
    manifest_url: str | None = None,
    version: str | None = None,
    mirror_base: str | None = None,
    force: bool = False,
    no_launchagents: bool = False,
    no_start: bool = False,
    no_client: bool = False,
    require_idle: bool = False,
) -> dict[str, Any]:
    paths.ensure_base_dirs()
    effective_portal = (
        normalize_mirror_base(mirror_base)
        or normalize_mirror_base(os.getenv("FOCUS_NOW_PORTAL_BASE"))
        or normalize_mirror_base(os.getenv("FOCUS_NOW_MIRROR_BASE"))
    )
    prev_portal_env = os.environ.get("FOCUS_NOW_PORTAL_BASE")
    if effective_portal:
        os.environ["FOCUS_NOW_PORTAL_BASE"] = effective_portal
    try:
        manifest_urls = resolve_manifest_urls(
            paths,
            manifest_url=manifest_url,
            version=version,
            mirror_base=effective_portal,
        )
        manifest, resolved_url = fetch_manifest_with_fallback(
            manifest_urls,
            expected_version=version,
        )
        target_version = manifest["version"]

        append_updater_log(paths, f"install started: target=v{target_version}, manifest={resolved_url}")
        release_dir, staged_ctl = stage_release(paths, manifest, resolved_url, force=force)
        if require_idle and not idle_for_migration(paths):
            raise FocusCtlError("存在未处理提醒或无法确认队列状态，已暂缓迁移。")
        atomic_symlink(release_dir, paths.current_link)
        _self_update_ctl(paths, staged_ctl)
        sync_install_tools(paths)

        # Ensure default configs exist without overwriting existing personalized files
        init_default_configs(paths, llm_provider="auto", force=False)
        if effective_portal:
            cfg = load_updater_config(paths)
            if (normalize_mirror_base(cfg.get("portal_base")) != effective_portal
                    or "portal_base:" not in paths.updater_config_file.read_text()):
                cfg["portal_base"] = effective_portal
                save_updater_config(paths, cfg)

        use_launchd = (not no_launchagents) and platform.system() == "Darwin"
        if use_launchd:
            write_launchagent_plists(paths)

        if not no_start:
            start_services(
                paths,
                use_launchagents=use_launchd,
                start_client=not no_client,
                verify_version=target_version,
            )

        write_updater_state(
            paths,
            {
                "current_version": target_version,
                "last_checked_at": utc_now_iso(),
                "last_updated_at": utc_now_iso(),
                "last_status": "installed",
                "last_error": None,
            },
        )
        append_updater_log(paths, f"install succeeded: v{target_version}")
        return {
            "ok": True,
            "action": "install",
            "version": target_version,
            "manifest_url": resolved_url,
            "home": str(paths.home),
        }
    finally:
        if prev_portal_env is None:
            os.environ.pop("FOCUS_NOW_PORTAL_BASE", None)
        else:
            os.environ["FOCUS_NOW_PORTAL_BASE"] = prev_portal_env


def cmd_install(args: argparse.Namespace) -> int:
    portal_override = _args_portal_base(args)
    paths = resolve_paths(portal_override)
    payload = _install_release(
        paths,
        manifest_url=args.manifest_url,
        version=args.version,
        mirror_base=portal_override,
        force=args.force,
        no_launchagents=args.no_launchagents,
        no_start=args.no_start,
        no_client=args.no_client,
    )
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def idle_for_migration(paths: RuntimePaths) -> bool:
    # Missing health is not a guarantee that the in-memory queue is empty.
    backend = http_get_json(paths.backend_health_url) or {}
    client = http_get_json(paths.client_health_url) or {}
    return bool(backend.get("ok") is True and client.get("ok") is True
                and backend.get("active_alerts") == 0 and backend.get("pending_snoozes") == 0
                and client.get("has_active_alert") is False)


def repair_version_drift(paths: RuntimePaths, version: str, *, auto: bool) -> bool:
    """Recover an interrupted switch even if the on-disk version already matches."""
    backend = http_get_json(paths.backend_health_url) or {}
    client = http_get_json(paths.client_health_url) or {}
    if backend.get("version") == version and (not client or client.get("app_version") == version):
        return False
    if client.get("has_active_alert") or backend.get("active_alerts") or backend.get("pending_snoozes"):
        return False
    start_services(paths, use_launchagents=True, start_client=bool(client) or not auto, verify_version=version)
    sync_install_tools(paths)
    return True


def cmd_update(args: argparse.Namespace) -> int:
    portal_override = _args_portal_base(args)
    paths = resolve_paths(portal_override)
    paths.ensure_base_dirs()

    with acquire_updater_lock(paths) as locked:
        if not locked:
            append_updater_log(paths, "update skipped: another update holds updater.lock")
            print(json.dumps({"ok": True, "action": "update", "status": "locked_skip"}, ensure_ascii=False))
            return 0

        updater_cfg = load_updater_config(paths)
        if args.auto and not updater_cfg.get("enabled", True):
            append_updater_log(paths, "auto-update skipped: disabled in updater.yaml")
            print(json.dumps({"ok": True, "action": "update", "status": "disabled"}, ensure_ascii=False))
            return 0

        current_ver = get_installed_version(paths)
        prev_portal_env = os.environ.get("FOCUS_NOW_PORTAL_BASE")
        if portal_override:
            os.environ["FOCUS_NOW_PORTAL_BASE"] = portal_override
        try:
            manifest_urls = resolve_manifest_urls(
                paths,
                manifest_url=args.manifest_url,
                version=args.version,
                mirror_base=portal_override,
            )
            try:
                manifest, resolved_url = fetch_manifest_with_fallback(
                    manifest_urls,
                    expected_version=args.version,
                )
            except Exception as exc:
                append_updater_log(paths, f"update check failed: {exc}")
                write_updater_state(
                    paths,
                    {
                        "last_checked_at": utc_now_iso(),
                        "last_status": "check_failed",
                        "last_error": str(exc),
                    },
                )
                raise

            target_ver = manifest["version"]
            if not args.force and not is_newer_version(target_ver, current_ver):
                if (not args.no_launchagents and platform.system() == "Darwin"
                        and _launchagents_installed(paths) and current_ver and not args.no_client):
                    repair_version_drift(paths, current_ver, auto=args.auto)
                write_updater_state(
                    paths,
                    {
                        "current_version": current_ver,
                        "last_checked_at": utc_now_iso(),
                        "last_status": "up_to_date",
                        "last_error": None,
                    },
                )
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "action": "update",
                            "status": "up_to_date",
                            "current_version": current_ver,
                            "latest_version": target_ver,
                        },
                        ensure_ascii=False,
                    )
                )
                return 0

            append_updater_log(paths, f"update staging: {current_ver} -> {target_ver} (manifest={resolved_url})")
            release_dir, staged_ctl = stage_release(paths, manifest, resolved_url, force=args.force)
        finally:
            if portal_override:
                if prev_portal_env is None:
                    os.environ.pop("FOCUS_NOW_PORTAL_BASE", None)
                else:
                    os.environ["FOCUS_NOW_PORTAL_BASE"] = prev_portal_env

        # Defer silent restart while an alert capsule is actively visible on screen
        client_health_before = http_get_json(paths.client_health_url, timeout=1.5)
        client_was_running = bool(client_health_before and client_health_before.get("ok") is True)
        if args.auto and updater_cfg.get("defer_on_active_capsule", True) and not args.force:
            defer_retries = max(0, int(args.defer_retries))
            defer_wait = max(0.0, float(args.defer_wait_seconds))
            attempt = 0
            def pending_alerts() -> bool:
                if client_health_before and client_health_before.get("has_active_alert"):
                    return True
                if args.no_launchagents:
                    return False
                current = http_get_json(paths.backend_health_url, timeout=1.5) or {}
                return bool(current.get("active_alerts") or current.get("pending_snoozes"))

            while pending_alerts():
                if attempt >= defer_retries:
                    append_updater_log(
                        paths,
                        f"update deferred: pending alerts after {defer_retries} retries (staged v{target_ver})",
                    )
                    write_updater_state(
                        paths,
                        {
                            "last_checked_at": utc_now_iso(),
                            "last_status": "deferred_active_alert",
                            "staged_version": target_ver,
                        },
                    )
                    print(
                        json.dumps(
                            {
                                "ok": True,
                                "action": "update",
                                "status": "deferred_active_alert",
                                "staged_version": target_ver,
                            },
                            ensure_ascii=False,
                        )
                    )
                    return 0
                attempt += 1
                time.sleep(defer_wait)
                client_health_before = http_get_json(paths.client_health_url, timeout=1.5)
                client_was_running = bool(client_health_before and client_health_before.get("ok") is True)

        prev_target: Path | None = None
        if paths.current_link.exists() or paths.current_link.is_symlink():
            prev_target = paths.current_link.resolve()

        use_launchd = (
            False
            if args.no_launchagents
            else (platform.system() == "Darwin" and _launchagents_installed(paths))
        )
        should_restart_client = (not args.no_client) and (client_was_running or not args.auto)

        ctl_backup = _self_update_ctl(paths, staged_ctl)
        atomic_symlink(release_dir, paths.current_link)

        try:
            start_services(
                paths,
                use_launchagents=use_launchd,
                start_client=should_restart_client,
                verify_version=target_ver,
            )
            sync_install_tools(paths)
        except Exception as exc:
            append_updater_log(paths, f"update FAILED for v{target_ver}: {exc}; rolling back...")
            rollback_error = _restore_previous_release(
                paths, prev_target, current_ver, use_launchagents=use_launchd,
                start_client=should_restart_client, ctl_backup=ctl_backup,
            )

            # Quarantine broken release directory so it is not reused accidentally
            failed_dir = paths.releases_dir / f".failed-v{target_ver}-{int(time.time())}"
            if release_dir.exists() and release_dir.resolve() != paths.current_link.resolve():
                try:
                    os.replace(release_dir, failed_dir)
                except OSError:
                    shutil.rmtree(release_dir, ignore_errors=True)

            outcome = f"rollback failed: {rollback_error}" if rollback_error else f"rolled back to v{current_ver}"
            detail = f"Update to v{target_ver} failed health check: {exc}. {outcome}"
            write_updater_state(
                paths,
                {
                    "current_version": get_installed_version(paths),
                    "last_checked_at": utc_now_iso(),
                    "last_status": "rollback_failed" if rollback_error else "rolled_back",
                    "failed_version": target_ver,
                    "last_error": detail,
                },
            )
            append_updater_log(paths, outcome)
            raise FocusCtlError(detail) from exc

        removed = prune_old_releases(
            paths, keep=int(updater_cfg.get("keep_releases", DEFAULT_KEEP_RELEASES)), previous=prev_target,
        )
        write_updater_state(
            paths,
            {
                "current_version": target_ver,
                "previous_version": current_ver,
                "last_checked_at": utc_now_iso(),
                "last_updated_at": utc_now_iso(),
                "last_status": "updated",
                "last_error": None,
            },
        )
        append_updater_log(paths, f"update succeeded: {current_ver} -> {target_ver} (pruned={removed})")
        print(
            json.dumps(
                {
                    "ok": True,
                    "action": "update",
                    "status": "updated",
                    "from_version": current_ver,
                    "to_version": target_ver,
                    "pruned": removed,
                },
                ensure_ascii=False,
            )
        )
        return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    paths = resolve_paths(_args_portal_base(args))
    with acquire_updater_lock(paths) as locked:
        if not locked:
            raise FocusCtlError("Cannot roll back while another update holds updater.lock")
        return _rollback_locked(args, paths)


def _rollback_locked(args: argparse.Namespace, paths: RuntimePaths) -> int:
    current_ver = get_installed_version(paths)
    cached = list_cached_releases(paths)
    candidates = [(ver, path) for ver, path in cached if ver != current_ver]
    if current_ver and not args.version:
        # A deferred upgrade is cached but has never passed the startup checks.
        candidates = [(ver, path) for ver, path in candidates if is_newer_version(current_ver, ver)]
        state = read_updater_state(paths)
        if state.get("current_version") == current_ver:
            candidates.sort(key=lambda item: item[0] != state.get("previous_version"))
    if not candidates:
        raise FocusCtlError("No previous cached release available to roll back to.")

    target_ver, target_path = candidates[0]
    if args.version:
        want = normalize_version(args.version)
        matched = [item for item in candidates if item[0] == want]
        if not matched:
            raise FocusCtlError(f"Requested rollback version v{want} is not in {paths.releases_dir}")
        target_ver, target_path = matched[0]

    previous = paths.current_link.resolve() if paths.current_link.exists() else None
    atomic_symlink(target_path, paths.current_link)
    use_launchd = False if args.no_launchagents else None
    try:
        start_services(paths, use_launchagents=use_launchd, start_client=not args.no_client, verify_version=target_ver)
        sync_install_tools(paths)
    except Exception as exc:
        recovery_error = _restore_previous_release(
            paths, previous, current_ver, use_launchagents=use_launchd, start_client=not args.no_client,
        )
        outcome = f"restore failed: {recovery_error}" if recovery_error else f"restored v{current_ver}"
        detail = f"Manual rollback to v{target_ver} failed: {exc}. {outcome}"
        write_updater_state(paths, {
            "current_version": get_installed_version(paths),
            "last_status": "manual_rollback_failed",
            "failed_version": target_ver,
            "last_error": detail,
        })
        append_updater_log(paths, detail)
        raise FocusCtlError(detail) from exc
    write_updater_state(
        paths,
        {
            "current_version": target_ver,
            "last_status": "manual_rollback",
            "last_error": None,
            "last_updated_at": utc_now_iso(),
        },
    )
    append_updater_log(paths, f"manual rollback succeeded: v{current_ver} -> v{target_ver}")
    print(
        json.dumps(
            {"ok": True, "action": "rollback", "from_version": current_ver, "to_version": target_ver},
            ensure_ascii=False,
        )
    )
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    paths.ensure_base_dirs()
    use_launchd = (not args.no_launchagents) and platform.system() == "Darwin"
    res = start_services(
        paths,
        use_launchagents=use_launchd,
        start_client=not args.no_client,
        verify_version=get_installed_version(paths),
    )
    print(json.dumps({"ok": True, "action": "start", **res}, ensure_ascii=False))
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    use_launchd = False if args.no_launchagents else None
    stop_services(paths, use_launchagents=use_launchd)
    print(json.dumps({"ok": True, "action": "stop"}, ensure_ascii=False))
    return 0


def cmd_restart(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    use_launchd = (not args.no_launchagents) and platform.system() == "Darwin" if args.no_launchagents else None
    stop_services(paths, use_launchagents=use_launchd)
    res = start_services(
        paths,
        use_launchagents=use_launchd,
        start_client=not args.no_client,
        verify_version=get_installed_version(paths),
    )
    print(json.dumps({"ok": True, "action": "restart", **res}, ensure_ascii=False))
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    paths = resolve_paths()
    backend_health = http_get_json(paths.backend_health_url, timeout=1.5)
    client_health = http_get_json(paths.client_health_url, timeout=1.5)
    payload = {
        "ok": True,
        "home": str(paths.home),
        "installed_version": get_installed_version(paths),
        "cached_releases": [ver for ver, _ in list_cached_releases(paths)],
        "auto_update": load_updater_config(paths),
        "updater_state": read_updater_state(paths),
        "launchagents_installed": _launchagents_installed(paths),
        "backend_health": backend_health,
        "client_health": client_health,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _model_command(paths: RuntimePaths, *args: str) -> subprocess.CompletedProcess:
    python = paths.current_link / "backend/.venv/bin/python"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FOCUS_NOW_LLM_", "DEEPSEEK_", "OPENAI_"))}
    env["PATH"] = discover_runtime_path()
    return subprocess.run(
        [str(python), "-I", "-m", "focus_now.cli.check_model", str(paths.config_dir), *args],
        env=env, capture_output=True, text=True, timeout=60,
    )


def verify_model(paths: RuntimePaths) -> bool:
    try:
        return _model_command(paths).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def configured_provider(paths: RuntimePaths) -> str:
    file = paths.config_dir / "llm.yaml"
    if not file.exists():
        return ""
    result = _model_command(paths, "--describe")
    if result.returncode:
        raise FocusCtlError("无法解析现有模型配置，已保留原文件。请检查 llm.yaml。")
    desc = json.loads(result.stdout)
    provider = desc["provider"].lower()
    # Pre-0.1.18 install --no-start could leave a generated empty API template behind.
    if (provider == "deepseek" and not desc["has_key"] and desc["model"] == "deepseek-flash"
            and file.read_text().startswith("# Stage 2 AI Judge 配置（OpenAI 兼容 HTTP 接口）")):
        return ""
    return provider


def runtime_issues(version: str | None, backend: dict, client: dict, *, need_client: bool = True) -> list[str]:
    issues = []
    if not version or backend.get("ok") is not True or backend.get("version") != version:
        issues.append("backend_version")
    if (backend.get("poller_alive") is not True or backend.get("feishu_connected") is not True
            or not backend.get("last_poll_at") or backend.get("last_poll_error")):
        issues.append("feishu_poll")
    if need_client:
        if client.get("ok") is not True or client.get("app_version") != version:
            issues.append("client_version")
        if client.get("connection_state") != "connected" or not backend.get("ws_clients"):
            issues.append("websocket")
    return issues


def agent_issues(paths: RuntimePaths, need_client: bool = True) -> list[str]:
    required = [BACKEND_LABEL, *([CLIENT_LABEL] if need_client else [])]
    issues = [label for label in required if not _launchctl_is_loaded(label)]
    if _launchctl_is_loaded(UPDATER_LABEL) != load_updater_config(paths)["enabled"]:
        issues.append(UPDATER_LABEL)
    return issues


def wait_until_ready(paths: RuntimePaths, version: str, need_client: bool, use_launchd: bool) -> list[str]:
    deadline = time.monotonic() + float(os.environ.get("FOCUS_NOW_VERIFY_TIMEOUT", "90"))
    while True:
        backend = http_get_json(paths.backend_health_url) or {}
        client = (http_get_json(paths.client_health_url) or {}) if need_client else {}
        issues = runtime_issues(version, backend, client, need_client=need_client)
        if not issues:
            return agent_issues(paths, need_client) if use_launchd else []
        if time.monotonic() >= deadline:
            return issues
        time.sleep(0.5)


def verify_welcome(paths: RuntimePaths) -> bool:
    try:
        response = send_welcome(paths)
    except (FocusCtlError, OSError, ValueError):
        return False
    expected = next((e["payload"]["alert_id"] for e in response.get("emitted_events", [])
                     if e.get("type") == "alert.popup" and e.get("payload", {}).get("alert_id")), None)
    if not response.get("ok") or not expected:
        return False
    deadline = time.monotonic() + min(15, float(os.environ.get("FOCUS_NOW_VERIFY_TIMEOUT", "15")))
    while True:
        snap = http_get_json(paths.client_health_url) or {}
        if snap.get("last_welcome_alert_id") == expected and not snap.get("is_headless_test"):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.15)


def cmd_doctor(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    uv_path: str | None = None
    try:
        uv_path = find_uv_bin()
    except FocusCtlError:
        uv_path = None

    lark_info = probe_lark_cli()
    traex_info = probe_traex_cli()
    doubao_info = probe_doubao_cli()
    config_files = {
        name: (paths.config_dir / name).exists()
        for name in ("profile.yaml", "rules.yaml", "focus_state.yaml", "llm.yaml", "updater.yaml")
    }
    backend_health = http_get_json(paths.backend_health_url, timeout=1.5)
    client_health = http_get_json(paths.client_health_url, timeout=1.5)
    installed_ver = get_installed_version(paths)

    issues = runtime_issues(installed_ver, backend_health or {}, client_health or {})
    if (paths.data_dir / "welcome.pending").exists():
        issues.append("welcome_unconfirmed")
    if platform.system() == "Darwin":
        issues.extend(agent_issues(paths))
    if not uv_path or not all(config_files.values()):
        issues.append("install_files")
    if not lark_info["user_ready"]:
        issues.append("feishu_auth")
    provider = (backend_health or {}).get("llm_provider")
    if ((provider in {"doubao", "doubao-cli", "doubao_cli"} and not doubao_info.get("ready"))
            or (provider in {"traex", "traecli"} and not traex_info.get("ready"))):
        issues.append("model_login")
    if not issues and not verify_model(paths):
        issues.append("model_probe")
    overall_ready = not issues
    report = {
        "ok": overall_ready,
        "issues": issues,
        "home": str(paths.home),
        "installed_version": installed_ver,
        "uv": {"installed": bool(uv_path), "path": uv_path},
        "lark_cli": lark_info,
        "traex": traex_info,
        "doubao": doubao_info,
        "configs": config_files,
        "updater": load_updater_config(paths),
        "updater_state": read_updater_state(paths),
        "launchagents_installed": _launchagents_installed(paths),
        "backend_health": backend_health,
        "client_health": client_health,
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"Focus-Now Doctor ({'READY' if overall_ready else 'NEEDS_ATTENTION'})")
        if issues:
            print("  待处理项目  " + "、".join(issues))
        print(f"  Home:        {paths.home}")
        print(f"  Version:     {installed_ver or 'not installed'}")
        print(f"  uv:          {uv_path or 'MISSING'}")
        print(
            f"  lark-cli:    {'READY' if lark_info['user_ready'] else 'NEEDS_AUTH'} "
            f"(missing_scopes={lark_info['missing_scopes']})"
        )
        print(
            f"  traex:       {'READY' if traex_info.get('ready') else ('NEEDS_LOGIN' if traex_info['installed'] else 'not installed')} "
            f"({traex_info['path'] or '-'})"
        )
        print(
            f"  doubao:      {'READY' if doubao_info.get('ready') else ('NEEDS_LOGIN' if doubao_info['installed'] else 'not installed')} "
            f"({doubao_info['path'] or '-'})"
        )
        print(f"  Backend:     {'OK v' + str(backend_health.get('version')) if backend_health else 'OFFLINE'}")
        print(f"  macOS App:   {'OK v' + str(client_health.get('app_version')) if client_health else 'OFFLINE'}")
        print(f"  Auto-Update: {'ON' if report['updater']['enabled'] else 'OFF'} (every {report['updater']['interval_seconds']}s)")
    return 0 if overall_ready else 1


def cmd_init_config(args: argparse.Namespace) -> int:
    paths = resolve_paths(_args_portal_base(args))
    paths.ensure_base_dirs()
    written = init_default_configs(
        paths,
        user_name=args.user_name,
        open_id=args.open_id,
        llm_provider=args.llm_provider,
        base_url=args.base_url,
        api_key=args.api_key,
        model=args.model,
        force=args.force,
        update_identity=args.update_identity,
        update_llm=args.update_llm,
    )
    print(json.dumps({"ok": True, "action": "init-config", "config_dir": str(paths.config_dir), "files": written}, ensure_ascii=False))
    return 0


def send_welcome(paths: RuntimePaths) -> dict:
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    msg_id = f"om_welcome_{time.time_ns()}"
    payload = {
        "messages": [
            {
                "message_id": msg_id,
                "chat_id": "oc_focus_now_welcome",
                "chat_type": "p2p",
                "chat_name": "Focus-Now 注意力护盾",
                "sender_id": "ou_focus_now_welcome",
                "sender_name": "Focus-Now 护盾",
                "is_from_self": False,
                "kind": "text",
                "content": "欢迎使用 Focus-Now！重要消息会像这样无打扰弹出，非重要消息已自动静默放过。",
                "timestamp": now_iso,
            }
        ],
        "coalesce_window_seconds": 0.0,
        "override_decision": {
            "priority": "P1",
            "should_popup": True,
            "stage": "rule_engine",
            "summary": "Focus-Now 护盾已就绪！重要消息将无打扰弹出，其余消息自动静默交还飞书。",
            "reason": "安装完成欢迎验证提醒",
            "action_hint": "点击「知道了」即可收起胶囊",
        },
    }
    return http_post_json(paths.backend_ingest_url, payload, timeout=5.0)


def cmd_test_capsule(_args: argparse.Namespace) -> int:
    resp = send_welcome(resolve_paths())
    print(json.dumps({"ok": True, "action": "test-capsule", "response": resp}, ensure_ascii=False))
    return 0


def cmd_auto_update(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    paths.ensure_base_dirs()
    cfg = load_updater_config(paths)
    if args.mode == "status":
        print(json.dumps({"ok": True, "auto_update": cfg, "state": read_updater_state(paths)}, ensure_ascii=False, indent=2))
        return 0
    cfg["enabled"] = args.mode == "on"
    save_updater_config(paths, cfg)
    if platform.system() == "Darwin" and _launchagents_installed(paths):
        write_launchagent_plists(paths)
        if cfg["enabled"]:
            _launchctl_bootstrap_and_kickstart(_plist_path(paths, UPDATER_LABEL), UPDATER_LABEL, kickstart=False)
        else:
            _launchctl_bootout(UPDATER_LABEL)
    print(json.dumps({"ok": True, "action": "auto-update", "enabled": cfg["enabled"]}, ensure_ascii=False))
    return 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    # launchd labels are shared by all installations within the GUI session.
    # A direct-mode sandbox must never boot out the user's installed services.
    stop_services(paths, use_launchagents=False)
    if platform.system() == "Darwin":
        for label in (CLIENT_LABEL, BACKEND_LABEL, UPDATER_LABEL):
            plist_file = _plist_path(paths, label)
            if not plist_file.is_file():
                continue
            try:
                plist = plistlib.loads(plist_file.read_bytes())
            except (OSError, plistlib.InvalidFileException, ValueError):
                continue
            owner = plist.get("EnvironmentVariables", {}).get("FOCUS_NOW_HOME")
            if plist.get("Label") != label or not owner or Path(owner).resolve() != paths.home:
                continue
            _launchctl_bootout(label)
            plist_file.unlink(missing_ok=True)

    for target in (paths.current_link, paths.releases_dir, paths.runtime_dir, paths.bin_dir):
        if target.is_symlink() or target.is_file():
            target.unlink(missing_ok=True)
        elif target.is_dir():
            shutil.rmtree(target, ignore_errors=True)

    # A partially completed login must not survive an uninstall.
    (paths.data_dir / "pending-auth.json").unlink(missing_ok=True)
    for qr in ("feishu.png", "doubao.png"):
        (paths.data_dir / "authorization" / qr).unlink(missing_ok=True)

    if args.purge_config:
        for target in (paths.config_dir, paths.data_dir):
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
        if paths.home.exists() and not any(paths.home.iterdir()):
            paths.home.rmdir()

    print(
        json.dumps(
            {
                "ok": True,
                "action": "uninstall",
                "purged_config": bool(args.purge_config),
                "preserved_config_dir": None if args.purge_config else str(paths.config_dir),
            },
            ensure_ascii=False,
        )
    )
    return 0


_URL_RE = re.compile(r"https?://[^\s\"'<>()]+")
_QR_IMAGE_RE = re.compile(r"QR_IMAGE\s*=\s*(.+)")


def _progress_log(message: str) -> None:
    print(f"[Focus-Now] {message}", file=sys.stderr, flush=True)


def open_on_desktop(target: str, *, app: str | None = None) -> bool:
    """Open a URL or image file on macOS desktop without raising."""
    if platform.system() != "Darwin":
        return False
    cmd = ["open", "-a", app, target] if app else ["open", target]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return res.returncode == 0
    except Exception:
        return False


def _extract_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        loaded = json.loads(text)
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            loaded = json.loads(text[start : end + 1])
            return loaded if isinstance(loaded, dict) else {}
        except Exception:
            pass
    return {}


def _extract_field_recursive(payload: Any, keys: tuple[str, ...]) -> str | None:
    if isinstance(payload, dict):
        for key in keys:
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for val in payload.values():
            found = _extract_field_recursive(val, keys)
            if found:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = _extract_field_recursive(item, keys)
            if found:
                return found
    return None


def _stream_command_with_popup(
    cmd: list[str],
    *,
    env: dict[str, str],
    cwd: str | None,
    timeout_seconds: float,
    on_line: Any,
) -> tuple[int, list[str], bool]:
    """Follow a login process. The user can still scan after a desktop-open failure."""
    deadline = time.monotonic() + max(5.0, timeout_seconds)
    lines: list[str] = []
    # An unlinked file keeps credentials private and remains writable after this
    # command returns auth_required. Closing a pipe instead can kill the login CLI.
    with tempfile.TemporaryFile() as output:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                start_new_session=True, env=env, cwd=cwd)
        offset = 0
        partial = b""
        while True:
            rc = proc.poll()
            chunk = os.pread(output.fileno(), 65536, offset)
            offset += len(chunk)
            partial += chunk
            while b"\n" in partial or (rc is not None and partial and not chunk):
                raw, _, partial = partial.partition(b"\n")
                line = raw.decode(errors="replace").rstrip("\r")
                lines.append(line)
                if on_line(line):
                    if rc is None:
                        threading.Thread(target=proc.wait, daemon=True).start()
                    return 2, lines, False
            if rc is not None and not chunk:
                return rc, lines, False
            if time.monotonic() >= deadline:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                return proc.returncode, lines, True
            if not chunk:
                time.sleep(0.1)


def _run_feishu_config_init(
    lark_bin: str,
    *,
    auth_timeout: float,
    allow_popup: bool,
) -> dict[str, Any]:
    env = os.environ.copy()
    env["PATH"] = discover_runtime_path(resolved_lark_cli=lark_bin)
    env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"

    def _attempt(extra_flags: list[str], remaining_sec: float) -> dict[str, Any]:
        opened_urls: list[str] = []
        popup_failed_url: str | None = None

        def _handle_line(line: str) -> bool:
            nonlocal popup_failed_url
            for match in _URL_RE.findall(line):
                url = match.rstrip(".,;)]}")
                if url in opened_urls:
                    continue
                opened_urls.append(url)
                if not allow_popup or not open_on_desktop(url):
                    popup_failed_url = url
                    return True
                _progress_log("已在浏览器打开飞书应用初始化页，请按页面提示确认，正在等待…")
            return False

        rc, out_lines, timed_out = _stream_command_with_popup(
            [lark_bin, "config", "init", "--new", *extra_flags],
            env=env,
            cwd=tempfile.gettempdir(),
            timeout_seconds=remaining_sec,
            on_line=_handle_line,
        )
        return {
            "ok": rc == 0 and not timed_out and popup_failed_url is None,
            "returncode": rc,
            "timed_out": timed_out,
            "opened_urls": opened_urls,
            "popup_failed_url": popup_failed_url,
            "output": "\n".join(out_lines[-20:]),
        }

    started = time.monotonic()
    first = _attempt([], auth_timeout)
    if not first["ok"] and "--force-init" in first["output"]:
        rem = max(15.0, auth_timeout - (time.monotonic() - started))
        return _attempt(["--force-init"], rem)
    return first


def _generate_feishu_qr_png(lark_bin: str, url: str) -> str | None:
    root = resolve_paths().data_dir / "authorization"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    qr_path = root / "feishu.png"
    qr_path.unlink(missing_ok=True)
    env = os.environ.copy()
    env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
    try:
        res = subprocess.run(
            [lark_bin, "auth", "qrcode", url, "--output", qr_path.name],
            capture_output=True,
            text=True,
            env=env,
            cwd=root,
            timeout=10,
        )
        if res.returncode == 0 and qr_path.is_file():
            qr_path.chmod(0o600)
            return str(qr_path)
    except Exception:
        pass
    return None


def ensure_feishu_auth(
    *,
    auth_timeout: float = DEFAULT_AUTH_TIMEOUT_SECONDS,
    allow_popup: bool = True,
) -> dict[str, Any]:
    """Ensure lark-cli is installed and authorized for the 4 read-only IM scopes, popping up & waiting."""
    pending = resolve_paths().data_dir / "pending-auth.json"
    info = probe_lark_cli()
    if info.get("user_ready"):
        pending.unlink(missing_ok=True)
        (pending.parent / "authorization/feishu.png").unlink(missing_ok=True)
        return {"ok": True, "status": "already_ready", "lark_cli": info, "warnings": []}

    if not info.get("installed"):
        _progress_log("未检测到可用的 @larksuite/cli，正在自动安装…")
        installed_ok, detail = _install_native_tool("lark")
        if not installed_ok:
            return {"ok": False, "status": "lark_cli_install_failed", "step": "feishu_install", "error": detail}
        info = probe_lark_cli()
        if not info.get("installed") or not info.get("path"):
            return {
                "ok": False,
                "status": "lark_cli_install_failed",
                "step": "feishu_install",
                "error": info.get("error") or "lark-cli still not discoverable after native installation",
            }
        if info.get("user_ready"):
            return {"ok": True, "status": "already_ready", "lark_cli": info, "warnings": []}

    lark_bin = str(info["path"])
    env = os.environ.copy()
    env["PATH"] = discover_runtime_path(resolved_lark_cli=lark_bin)
    env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
    scope_str = " ".join(REQUIRED_FEISHU_IM_SCOPES)
    deadline = time.monotonic() + max(20.0, auth_timeout)
    opened_console_urls: set[str] = set()
    did_config_init = False
    warnings: list[str] = []
    last_url: str | None = None
    last_qr_path: str | None = None

    while time.monotonic() < deadline:
        # Resume only this exact unexpired user grant. Never print its redemption code.
        try:
            saved = json.loads(pending.read_text())
            resuming = (saved["expires_at"] > time.time() and saved["scope"] == scope_str
                        and saved["cli"] == lark_bin and bool(saved["device_code"]) and bool(saved["verification_url"]))
        except (OSError, ValueError, KeyError, TypeError):
            resuming = False
        if resuming:
            payload, raw_combined = saved, ""
        else:
            pending.unlink(missing_ok=True)
            init_res = subprocess.run(
                [lark_bin, "auth", "login", "--scope", scope_str, "--no-wait", "--json"],
                capture_output=True, text=True, env=env, timeout=25,
            )
            raw_combined = "\n".join(part for part in (init_res.stdout, init_res.stderr) if part).strip()
            payload = _extract_json_object(init_res.stdout) or _extract_json_object(raw_combined)
        lowered = raw_combined.lower()

        verification_url = _extract_field_recursive(
            payload,
            ("verification_uri_complete", "verification_url", "verificationUrl", "verificationUriComplete", "url"),
        )
        device_code = _extract_field_recursive(payload, ("device_code", "deviceCode"))
        console_url = _extract_field_recursive(payload, ("console_url", "consoleUrl"))

        if (
            not verification_url
            and not console_url
            and not did_config_init
            and any(
                marker in lowered
                for marker in ("config init", "not configured", "app_id", "appid", "no profile", "未配置")
            )
        ):
            did_config_init = True
            rem = max(20.0, deadline - time.monotonic())
            cfg_res = _run_feishu_config_init(lark_bin, auth_timeout=rem, allow_popup=allow_popup)
            if cfg_res.get("popup_failed_url"):
                url = str(cfg_res["popup_failed_url"])
                qr_path = _generate_feishu_qr_png(lark_bin, url)
                return {
                    "ok": False,
                    "status": "auth_required",
                    "step": "feishu_config_init",
                    "verification_url": url,
                    "qr_path": qr_path,
                    "error": "Unable to open browser automatically; please open the URL to finish Feishu app setup.",
                }
            if not cfg_res.get("ok") and not cfg_res.get("timed_out"):
                return {"ok": False, "status": "feishu_config_failed", "step": "feishu_config_init",
                        "error": "飞书应用初始化失败，请检查应用权限和网络。"}
            if cfg_res.get("timed_out"):
                return {
                    "ok": False,
                    "status": "auth_timeout",
                    "step": "feishu_config_init",
                    "opened_urls": cfg_res.get("opened_urls", []),
                    "error": "Timed out waiting for Feishu app initialization.",
                }
            continue

        if console_url and not device_code:
            last_url = console_url
            if console_url not in opened_console_urls:
                opened_console_urls.add(console_url)
                if allow_popup:
                    if not open_on_desktop(console_url):
                        qr_path = _generate_feishu_qr_png(lark_bin, console_url)
                        return {
                            "ok": False,
                            "status": "auth_required",
                            "step": "feishu_console_scopes",
                            "console_url": console_url,
                            "qr_path": qr_path,
                            "error": "Enable the 4 read-only IM scopes and publish a new app version in Feishu console.",
                        }
                _progress_log(
                    f"已在浏览器打开飞书开发者后台权限页（{console_url}），请开通 4 个只读 IM 权限并发布版本，正在自动等待生效…"
                )
            time.sleep(min(5.0, max(0.5, deadline - time.monotonic())))
            continue

        if verification_url and device_code:
            last_url = verification_url
            if not resuming:
                try:
                    lifetime = min(600, max(1, int(payload.get("expires_in", 600))))
                except (TypeError, ValueError):
                    lifetime = 600
                _write_private(pending, json.dumps({
                    "cli": lark_bin, "scope": scope_str, "expires_at": time.time() + lifetime,
                    "verification_url": verification_url, "device_code": device_code,
                }))
            last_qr_path = _generate_feishu_qr_png(lark_bin, verification_url)
            if resuming:
                _progress_log("继续等待上一次飞书授权…")
            elif allow_popup:
                if not open_on_desktop(verification_url):
                    return {
                        "ok": False,
                        "status": "auth_required",
                        "step": "feishu_oauth",
                        "verification_url": verification_url,
                        "qr_path": last_qr_path,
                        "error": "Unable to open browser automatically; please authorize via the link/QR code.",
                    }
                _progress_log(
                    "已在浏览器打开飞书只读授权页，请点击「同意授权」，授权通过后将自动继续安装…"
                )
            else:
                _progress_log(f"飞书授权链接：{verification_url}（正在等待授权完成…）")

            remaining = max(10.0, deadline - time.monotonic())
            try:
                poll_res = subprocess.run(
                    [lark_bin, "auth", "login", "--device-code", device_code, "--json"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=remaining,
                )
            except subprocess.TimeoutExpired:
                return {
                    "ok": False,
                    "status": "auth_timeout",
                    "step": "feishu_oauth",
                    "verification_url": verification_url,
                    "qr_path": last_qr_path,
                    "error": "Timed out waiting for Feishu OAuth approval.",
                }

            pending.unlink(missing_ok=True)
            poll_payload = _extract_json_object(poll_res.stdout) or _extract_json_object(poll_res.stderr)
            if poll_res.returncode == 0 and poll_payload.get("ok") is not False:
                if poll_payload.get("refresh_token_issued") is False:
                    warnings.append(
                        "飞书本次未签发 refresh_token，约 2 小时后可能需重新授权；建议在飞书开发者后台开启「刷新 user_access_token」并发布版本。"
                    )
                if last_qr_path:
                    Path(last_qr_path).unlink(missing_ok=True)
                refreshed = probe_lark_cli()
                if refreshed.get("user_ready"):
                    return {
                        "ok": True,
                        "status": "authorized",
                        "lark_cli": refreshed,
                        "warnings": warnings,
                    }
                return {
                    "ok": False,
                    "status": "feishu_scopes_incomplete",
                    "step": "feishu_oauth",
                    "lark_cli": refreshed,
                    "error": f"Authorized, but missing scopes: {refreshed.get('missing_scopes')}",
                }

            poll_text = ((poll_res.stdout or "") + "\n" + (poll_res.stderr or "")).lower()
            if "expired" in poll_text and (deadline - time.monotonic()) > 15.0:
                _progress_log("飞书授权链接已过期，正在自动刷新并重新弹出…")
                continue
            return {
                "ok": False,
                "status": "feishu_auth_failed",
                "step": "feishu_oauth",
                "verification_url": verification_url,
                "qr_path": last_qr_path,
                "error": "飞书授权未通过，请检查应用权限或重新授权。",
            }

        # Fallback: maybe already authorized by concurrent browser tab
        refreshed = probe_lark_cli()
        if refreshed.get("user_ready"):
            return {"ok": True, "status": "authorized", "lark_cli": refreshed, "warnings": warnings}
        return {
            "ok": False,
            "status": "feishu_auth_failed",
            "step": "feishu_oauth",
            "error": "飞书登录未返回有效授权请求，请检查应用配置或网络。",
        }

    return {
        "ok": False,
        "status": "auth_timeout",
        "step": "feishu_oauth",
        "verification_url": last_url,
        "qr_path": last_qr_path,
        "error": "Timed out waiting for Feishu authorization.",
    }


def ensure_doubao_auth(
    *,
    auth_timeout: float = DEFAULT_AUTH_TIMEOUT_SECONDS,
    allow_popup: bool = True,
) -> dict[str, Any]:
    """Ensure @bytedance/doubao-cli is installed and logged in on Apple Silicon, popping up QR & waiting."""
    info = probe_doubao_cli()
    if info.get("ready"):
        (resolve_paths().data_dir / "authorization/doubao.png").unlink(missing_ok=True)
        return {"ok": True, "status": "already_ready", "doubao": info}

    arch = (platform.machine() or "").lower()
    if arch not in {"arm64", "aarch64"}:
        return {
            "ok": False,
            "status": "unsupported_arch",
            "step": "doubao_install",
            "arch": arch,
            "error": f"@bytedance/doubao-cli requires Apple Silicon (arm64), current arch is {arch}",
        }

    if not info.get("installed"):
        _progress_log("正在安装豆包工作 CLI 官方签名包…")
        installed_ok, detail = _install_native_tool("doubao")
        if not installed_ok:
            return {"ok": False, "status": "doubao_install_failed", "step": "doubao_install", "error": detail}
        info = probe_doubao_cli()
        if not info.get("installed") or not info.get("path"):
            return {
                "ok": False,
                "status": "doubao_install_failed",
                "step": "doubao_install",
                "error": "doubao binary not found after native installation",
            }
        if info.get("ready"):
            return {"ok": True, "status": "already_ready", "doubao": info}

    doubao_bin = str(info["path"])
    env = os.environ.copy()
    env["PATH"] = discover_runtime_path()
    deadline = time.monotonic() + max(25.0, auth_timeout)
    last_qr_copy: str | None = None

    while time.monotonic() < deadline:
        remaining = max(15.0, deadline - time.monotonic())
        opened_qr: list[str] = []
        popup_failed = False

        def _handle_line(line: str) -> bool:
            nonlocal popup_failed, last_qr_copy
            match = _QR_IMAGE_RE.search(line)
            if not match:
                return False
            qr_path = match.group(1).strip().strip('"').strip("'")
            if not qr_path or qr_path in opened_qr:
                return False
            opened_qr.append(qr_path)
            if Path(qr_path).is_file():
                try:
                    fallback_copy = resolve_paths().data_dir / "authorization/doubao.png"
                    _copy_atomic(Path(qr_path), fallback_copy)
                    last_qr_copy = str(fallback_copy)
                except OSError:
                    last_qr_copy = qr_path
            if allow_popup:
                if open_on_desktop(qr_path, app="Preview"):
                    _progress_log(
                        "已打开豆包工作登录二维码，请使用手机飞书扫码确认，正在等待…"
                    )
                else:
                    popup_failed = True
                    return True
            else:
                _progress_log(f"豆包工作登录二维码路径：{qr_path}（正在等待扫码完成…）")
            return False

        rc, out_lines, timed_out = _stream_command_with_popup(
            [doubao_bin, "login", "--qr=png"],
            env=env,
            cwd=tempfile.gettempdir(),
            timeout_seconds=min(remaining, 90.0),
            on_line=_handle_line,
        )
        if popup_failed:
            return {
                "ok": False,
                "status": "auth_required",
                "step": "doubao_login",
                "qr_path": last_qr_copy,
                "error": "Unable to open Preview automatically; please scan the Doubao QR code image.",
            }

        refreshed = probe_doubao_cli()
        if refreshed.get("ready"):
            if last_qr_copy and Path(last_qr_copy) == resolve_paths().data_dir / "authorization/doubao.png":
                Path(last_qr_copy).unlink(missing_ok=True)
            return {"ok": True, "status": "authorized", "doubao": refreshed}

        expired = any(word in " ".join(out_lines).lower() for word in ("expired", "过期", "超时"))
        if (timed_out or expired) and (deadline - time.monotonic()) > 15.0:
            _progress_log("豆包工作登录二维码已过期，正在自动刷新并重新弹出…")
            continue

        return {
            "ok": False,
            "status": "doubao_auth_failed",
            "step": "doubao_login",
            "qr_path": last_qr_copy,
            "error": f"豆包登录未完成（退出码 {rc}），请检查网络和登录权限。",
        }

    return {
        "ok": False,
        "status": "auth_timeout",
        "step": "doubao_login",
        "qr_path": last_qr_copy,
        "error": "Timed out waiting for Doubao Work CLI QR scan.",
    }


def _setup_failure(status: str, step: str, error: str, **extra: Any) -> int:
    _progress_log(error)
    print(json.dumps(dict(ok=False, action="setup", status=status, step=step, error=error, **extra), ensure_ascii=False))
    return 2


def _read_api_settings(args: argparse.Namespace) -> bool:
    if args.api_key and (args.llm_provider != "openai" or (args.base_url and args.model)):
        return True
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        return False
    _progress_log("此 Mac 需配置可用的模型服务，请在本机输入，密钥不会回显。")
    try:
        args.base_url = args.base_url or input("模型服务地址 > ").strip()
        args.model = args.model or input("模型名称 > ").strip()
        args.api_key = args.api_key or getpass.getpass("API Key > ").strip()
    except (EOFError, KeyboardInterrupt):
        return False
    url = urllib.parse.urlparse(args.base_url)
    return bool(args.model and args.api_key and url.hostname and (
        url.scheme == "https" or (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"})
    ))


def cmd_setup(args: argparse.Namespace) -> int:
    paths = resolve_paths(_args_portal_base(args))
    paths.ensure_base_dirs()
    with acquire_updater_lock(paths) as locked:
        if not locked:
            return _setup_failure("busy", "lock", "已有安装或升级任务在运行，请等待它完成。")
        return _setup_locked(paths, args)


def _setup_locked(paths: RuntimePaths, args: argparse.Namespace) -> int:
    installed = get_installed_version(paths)
    if args.require_idle and not idle_for_migration(paths):
        return _setup_failure("busy", "migration", "存在未处理提醒或队列状态未知，已暂缓迁移。")
    if not installed or args.force or args.manifest_url or (args.version and args.version != installed):
        _progress_log("下载并校验 Focus-Now 安装包…")
        release = _install_release(
            paths, manifest_url=args.manifest_url, version=args.version, mirror_base=_args_portal_base(args),
            force=args.force, no_launchagents=True, no_start=True, no_client=args.no_client, require_idle=args.require_idle,
        )
        installed = release["version"]
    else:
        sync_install_tools(paths)
    _activate_runtime(paths)
    _ensure_node_for_wrappers()
    auth = dict(auth_timeout=max(20.0, args.auth_timeout), allow_popup=not args.no_popup)
    feishu = ensure_feishu_auth(**auth)
    if not feishu["ok"]:
        _progress_log(feishu.get("error") or "飞书授权尚未完成。")
        print(json.dumps({"action": "setup", **feishu}, ensure_ascii=False))
        return 2

    existing = configured_provider(paths)
    requested = args.llm_provider.strip().lower()
    keep = bool(existing and (requested == "auto" or (
        requested == existing and not any((args.api_key, args.base_url, args.model)))))
    chosen = existing if keep else requested
    if chosen in {"auto", "doubao", "doubao-cli", "doubao_cli"}:
        result = ensure_doubao_auth(**auth)
        if result["ok"]:
            chosen = "doubao"
        elif chosen == "auto" and result["status"] == "unsupported_arch":
            chosen = "traex" if probe_traex_cli().get("ready") else "openai"
        elif chosen == "auto" and result["status"] == "doubao_install_failed" and probe_traex_cli().get("ready"):
            chosen = "traex"
        else:
            _progress_log(result.get("error") or "豆包工作 CLI 尚未就绪。")
            print(json.dumps({"action": "setup", **result}, ensure_ascii=False))
            return 2

    if chosen in {"traex", "traecli"} and not probe_traex_cli().get("ready"):
        return _setup_failure("traex_not_ready", "llm_config", "请先登录已配置的 traex。")
    if chosen not in {"traex", "traecli", "doubao"} and not keep:
        args.llm_provider = chosen
        if not _read_api_settings(args):
            return _setup_failure("needs_openai_config", "llm_config",
                                  "请在本机终端执行 ~/.focus-now/bin/focus-ctl setup --llm-provider openai 配置模型。")

    identity = feishu["lark_cli"]
    # Keep a user's chosen display name and YAML formatting on same-account reinstalls.
    profile = paths.config_dir / "profile.yaml"
    same_account = False
    if profile.exists() and identity.get("open_id"):
        value = re.search(r"(?m)^feishu_open_id:[ \t]*([^#\n]*)", profile.read_text())
        same_account = bool(value and value.group(1).strip().strip("\"'") == identity["open_id"])
    init_default_configs(paths, user_name=identity.get("user_name"), open_id=identity.get("open_id"),
                         llm_provider=chosen, base_url=args.base_url, api_key=args.api_key, model=args.model,
                         update_identity=not same_account, update_llm=not keep)
    _progress_log("使用一条合成消息验证模型，不发送真实聊天内容…")
    if not verify_model(paths):
        return _setup_failure("model_unavailable", "model_probe", "模型实测未通过，请检查登录状态或模型配置。")

    use_launchd = not args.no_launchagents and platform.system() == "Darwin"
    _progress_log("启动菜单栏应用，等待飞书首次轮询和客户端连接…")
    if args.require_idle and not idle_for_migration(paths):
        return _setup_failure("busy", "migration", "有新提醒或队列状态未知，暂不重启，稍后再续跑。")
    if use_launchd and _launchctl_is_loaded(UPDATER_LABEL):
        # A foreground migration can replace a legacy job using the old distribution source.
        # This is never called by the scheduled update worker.
        _launchctl_bootout(UPDATER_LABEL)
    start_services(paths, use_launchagents=use_launchd, start_client=not args.no_client, verify_version=installed)
    issues = wait_until_ready(paths, installed, not args.no_client, use_launchd)
    if issues:
        return _setup_failure("not_ready", "health", "服务未就绪：" + "、".join(issues), issues=issues)
    show = not args.no_test_capsule and not args.no_client
    if show:
        _write_private(paths.data_dir / "welcome.pending", installed)
    if show and not verify_welcome(paths):
        return _setup_failure("welcome_unconfirmed", "welcome", "客户端暂未确认欢迎胶囊已展示，请检查菜单栏连接。")
    status = "ready" if show else "started"
    if show:
        (paths.data_dir / "welcome.pending").unlink(missing_ok=True)
        _progress_log("Focus-Now Doctor (READY)  飞书、模型、客户端和欢迎胶囊验证通过。")
    print(json.dumps({"ok": True, "action": "setup", "status": status, "version": installed,
                      "llm_provider": chosen, "welcome_capsule_sent": show,
                      "auto_update": use_launchd and load_updater_config(paths)["enabled"],
                      "warnings": feishu.get("warnings", [])}, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="focus-ctl",
        description="Focus-Now deterministic installer, service manager, and silent auto-updater.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_install = sub.add_parser("install", help="Install Focus-Now from release manifest.")
    p_install.add_argument("--version", default=None, help="Specific SemVer version (default: latest release).")
    p_install.add_argument("--manifest-url", default=None, help="Override manifest.json URL or local path.")
    p_install.add_argument("--portal-base", default=None, help=f"Intranet portal base URL (default: {DEFAULT_PORTAL_BASE}).")
    p_install.add_argument("--mirror-base", default=None, help="Alias of --portal-base.")
    p_install.add_argument("--dist-repo", default=None, help=argparse.SUPPRESS)
    p_install.add_argument("--force", action="store_true", help="Reinstall target release even if cached.")
    p_install.add_argument("--no-launchagents", action="store_true", help="Do not register macOS LaunchAgents.")
    p_install.add_argument("--no-start", action="store_true", help="Install files without starting services.")
    p_install.add_argument("--no-client", action="store_true", help="Skip starting FocusNow.app.")
    p_install.set_defaults(func=cmd_install)

    p_setup = sub.add_parser(
        "setup",
        help="Continuously install, pop up & wait for Feishu/Doubao auth, configure, start, and verify Focus-Now.",
    )
    p_setup.add_argument("--version", default=None, help="Specific SemVer version (default: latest release).")
    p_setup.add_argument("--manifest-url", default=None, help="Override manifest.json URL or local path.")
    p_setup.add_argument("--portal-base", default=None, help=f"Intranet portal base URL (default: {DEFAULT_PORTAL_BASE}).")
    p_setup.add_argument("--mirror-base", default=None, help="Alias of --portal-base.")
    p_setup.add_argument("--dist-repo", default=None, help=argparse.SUPPRESS)
    p_setup.add_argument("--require-idle", action="store_true", help="Require empty active and snoozed queues before migration.")
    p_setup.add_argument("--force", action="store_true", help="Reinstall target release even if cached.")
    p_setup.add_argument("--llm-provider", choices=("auto","doubao","traex","openai","deepseek","ark"), default="auto", help="auto | doubao | traex | openai | deepseek | ark")
    p_setup.add_argument("--base-url", default=None, help="OpenAI-compatible base URL.")
    p_setup.add_argument("--api-key", default=None, help="OpenAI-compatible API key.")
    p_setup.add_argument("--model", default=None, help="Model name override.")
    p_setup.add_argument(
        "--auth-timeout",
        type=float,
        default=DEFAULT_AUTH_TIMEOUT_SECONDS,
        help="Max seconds to wait for each interactive authorization (default: 300).",
    )
    p_setup.add_argument("--no-popup", action="store_true", help="Do not invoke macOS 'open' for browser/QR popups.")
    p_setup.add_argument("--no-test-capsule", action="store_true", help="Skip sending the welcome test capsule.")
    p_setup.add_argument("--no-launchagents", action="store_true", help="Start directly without LaunchAgents.")
    p_setup.add_argument("--no-client", action="store_true", help="Skip starting FocusNow.app.")
    p_setup.set_defaults(func=cmd_setup)

    p_update = sub.add_parser("update", help="Check and apply release update with automatic rollback.")
    p_update.add_argument("--auto", action="store_true", help="Run in background auto-update mode.")
    p_update.add_argument("--force", action="store_true", help="Force reinstall even if already at same version.")
    p_update.add_argument("--version", default=None, help="Target specific SemVer version.")
    p_update.add_argument("--manifest-url", default=None, help="Override manifest.json URL or local path.")
    p_update.add_argument("--portal-base", default=None, help="Override intranet portal base URL.")
    p_update.add_argument("--mirror-base", default=None, help="Alias of --portal-base.")
    p_update.add_argument("--dist-repo", default=None, help=argparse.SUPPRESS)
    p_update.add_argument("--no-launchagents", action="store_true", help="Use direct process restart mode.")
    p_update.add_argument("--no-client", action="store_true", help="Skip restarting FocusNow.app.")
    p_update.add_argument("--defer-retries", type=int, default=3, help="Retries when capsule is active.")
    p_update.add_argument("--defer-wait-seconds", type=float, default=20.0, help="Wait seconds per deferral retry.")
    p_update.set_defaults(func=cmd_update)

    p_rollback = sub.add_parser("rollback", help="Roll back to the previous cached release.")
    p_rollback.add_argument("--version", default=None, help="Specific cached version to roll back to.")
    p_rollback.add_argument("--portal-base", default=None, help="Override intranet portal base URL.")
    p_rollback.add_argument("--dist-repo", default=None, help=argparse.SUPPRESS)
    p_rollback.add_argument("--no-launchagents", action="store_true", help="Use direct process restart mode.")
    p_rollback.add_argument("--no-client", action="store_true", help="Skip restarting FocusNow.app.")
    p_rollback.set_defaults(func=cmd_rollback)

    p_start = sub.add_parser("start", help="Start Focus-Now backend and macOS client.")
    p_start.add_argument("--no-launchagents", action="store_true", help="Start directly without LaunchAgents.")
    p_start.add_argument("--no-client", action="store_true", help="Start backend only.")
    p_start.set_defaults(func=cmd_start)

    p_stop = sub.add_parser("stop", help="Stop Focus-Now backend and macOS client.")
    p_stop.add_argument("--no-launchagents", action="store_true", help="Stop direct-mode PIDs only.")
    p_stop.set_defaults(func=cmd_stop)

    p_restart = sub.add_parser("restart", help="Restart Focus-Now services.")
    p_restart.add_argument("--no-launchagents", action="store_true", help="Use direct process mode.")
    p_restart.add_argument("--no-client", action="store_true", help="Restart backend only.")
    p_restart.set_defaults(func=cmd_restart)

    p_status = sub.add_parser("status", help="Show version, health, and auto-update status JSON.")
    p_status.set_defaults(func=cmd_status)

    p_doctor = sub.add_parser("doctor", help="Run full prerequisite and runtime health diagnostics.")
    p_doctor.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    p_doctor.set_defaults(func=cmd_doctor)

    p_init = sub.add_parser("init-config", help="Initialize neutral default YAML configs without overwriting.")
    p_init.add_argument("--user-name", default=None, help="User display name (auto-detected from lark-cli if omitted).")
    p_init.add_argument("--open-id", default=None, help="Feishu open_id (auto-detected from lark-cli if omitted).")
    p_init.add_argument("--llm-provider", default="auto", help="auto | doubao | traex | deepseek | openai | ark")
    p_init.add_argument("--base-url", default=None, help="OpenAI-compatible base URL.")
    p_init.add_argument("--api-key", default=None, help="OpenAI-compatible API key.")
    p_init.add_argument("--model", default=None, help="Model name override.")
    p_init.add_argument("--portal-base", default=None, help="Override intranet portal base URL.")
    p_init.add_argument("--dist-repo", default=None, help=argparse.SUPPRESS)
    p_init.add_argument("--update-identity", action="store_true", help="Refresh only user_name & feishu_open_id in profile.yaml.")
    p_init.add_argument("--update-llm", action="store_true", help="Overwrite only llm.yaml without touching profile/rules.")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing YAML configs.")
    p_init.set_defaults(func=cmd_init_config)

    p_test = sub.add_parser("test-capsule", help="Send a safe local loopback welcome capsule.")
    p_test.set_defaults(func=cmd_test_capsule)

    p_auto = sub.add_parser("auto-update", help="Enable, disable, or inspect 12-hour silent auto-update.")
    p_auto.add_argument("mode", choices=("on", "off", "status"))
    p_auto.set_defaults(func=cmd_auto_update)

    p_uninst = sub.add_parser("uninstall", help="Unload LaunchAgents and remove installed binaries/releases.")
    p_uninst.add_argument("--purge-config", action="store_true", help="Also delete personal config & data directories.")
    p_uninst.set_defaults(func=cmd_uninstall)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except subprocess.TimeoutExpired:
        print(json.dumps({"ok": False, "error": "操作超时，请检查网络后续跑。"}, ensure_ascii=False), file=sys.stderr)
        return 1
    except (FocusCtlError, OSError, tarfile.TarError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
