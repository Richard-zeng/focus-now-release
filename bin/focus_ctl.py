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
import time
from typing import Any, Iterator
import urllib.error
import urllib.parse
import urllib.request

CTL_VERSION = "1.0.0"
DEFAULT_DIST_REPO = "Richard-zeng/focus-now-release"
DEFAULT_UPDATE_INTERVAL_SECONDS = 43200  # 12 hours
DEFAULT_KEEP_RELEASES = 2
DEFAULT_BACKEND_HOST = "127.0.0.1"
DEFAULT_BACKEND_PORT = 8765
DEFAULT_CLIENT_PORT = 47891
DEFAULT_HEALTH_TIMEOUT = 25.0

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
    dist_repo: str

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


def resolve_paths(dist_repo_override: str | None = None) -> RuntimePaths:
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
    dist_repo = (
        (dist_repo_override or "").strip()
        or os.getenv("FOCUS_NOW_DIST_REPO", "").strip()
        or DEFAULT_DIST_REPO
    )
    return RuntimePaths(
        home=home,
        launchagents_dir=launchagents_dir,
        backend_host=backend_host,
        backend_port=backend_port,
        client_port=client_port,
        dist_repo=dist_repo,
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


def load_updater_config(paths: RuntimePaths) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "enabled": True,
        "interval_seconds": int(
            os.getenv("FOCUS_NOW_UPDATE_INTERVAL_SECONDS", str(DEFAULT_UPDATE_INTERVAL_SECONDS))
        ),
        "dist_repo": paths.dist_repo,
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
        elif key == "dist_repo" and val:
            cfg[key] = val
    return cfg


def save_updater_config(paths: RuntimePaths, cfg: dict[str, Any]) -> Path:
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    rendered = "\n".join(
        [
            "# Focus-Now 自动更新配置（每 12 小时静默检查 GitHub Release）",
            f"enabled: {'true' if cfg.get('enabled', True) else 'false'}",
            f"interval_seconds: {int(cfg.get('interval_seconds', DEFAULT_UPDATE_INTERVAL_SECONDS))}",
            f"dist_repo: {json.dumps(str(cfg.get('dist_repo', paths.dist_repo)), ensure_ascii=False)}",
            f"keep_releases: {max(2, int(cfg.get('keep_releases', DEFAULT_KEEP_RELEASES)))}",
            f"defer_on_active_capsule: {'true' if cfg.get('defer_on_active_capsule', True) else 'false'}",
            "",
        ]
    )
    paths.updater_config_file.write_text(rendered, encoding="utf-8")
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
            "Could not find 'uv'. Install it first: curl -LsSf https://astral.sh/uv/install.sh | sh"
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


def fetch_bytes(url: str, timeout: float = 20.0) -> bytes:
    resolved = _resolve_url_or_path(url)
    req = urllib.request.Request(
        resolved,
        headers={"User-Agent": f"focus-ctl/{CTL_VERSION}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.URLError as exc:
        raise FocusCtlError(f"Failed to fetch {resolved}: {exc}") from exc


def download_and_verify(
    url: str,
    dest_path: Path,
    expected_sha256: str | None = None,
    *,
    base_url: str | None = None,
    timeout: float = 60.0,
) -> Path:
    resolved = _resolve_url_or_path(url, base_url=base_url)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(
        resolved,
        headers={"User-Agent": f"focus-ctl/{CTL_VERSION}"},
    )
    hasher = hashlib.sha256()
    tmp_path = dest_path.parent / f".{dest_path.name}.part.{os.getpid()}"
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, tmp_path.open("wb") as out:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                hasher.update(chunk)
                out.write(chunk)
    except Exception as exc:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise FocusCtlError(f"Failed to download {resolved}: {exc}") from exc

    digest = hasher.hexdigest().lower()
    if expected_sha256:
        expected_clean = expected_sha256.strip().lower()
        if digest != expected_clean:
            tmp_path.unlink(missing_ok=True)
            raise ChecksumMismatchError(
                f"SHA-256 mismatch for {dest_path.name}: expected {expected_clean}, got {digest}"
            )

    os.replace(tmp_path, dest_path)
    return dest_path


def resolve_manifest_url(
    paths: RuntimePaths,
    *,
    manifest_url: str | None = None,
    version: str | None = None,
) -> str:
    if manifest_url:
        return _resolve_url_or_path(manifest_url)
    env_url = os.getenv("FOCUS_NOW_MANIFEST_URL", "").strip()
    if env_url:
        return _resolve_url_or_path(env_url)
    cfg = load_updater_config(paths)
    repo = str(cfg.get("dist_repo") or paths.dist_repo).strip()
    if version:
        norm = normalize_version(version)
        return f"https://github.com/{repo}/releases/download/v{norm}/manifest.json"
    return f"https://github.com/{repo}/releases/latest/download/manifest.json"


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
    with tarfile.open(archive_path, "r:gz") as tar:
        for member in tar.getmembers():
            member_path = (dest_resolved / member.name).resolve()
            if not str(member_path).startswith(str(dest_resolved) + os.sep) and member_path != dest_resolved:
                raise FocusCtlError(f"Unsafe tar path detected: {member.name}")
            if member.issym() or member.islnk():
                link_target = Path(member.linkname)
                if link_target.is_absolute():
                    raise FocusCtlError(f"Unsafe absolute symlink in archive: {member.name}")
        extract_kwargs: dict[str, Any] = {}
        if sys.version_info >= (3, 12):
            extract_kwargs["filter"] = "data"
        tar.extractall(path=dest_resolved, **extract_kwargs)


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
    if release_dir.exists() and (release_dir / "VERSION").exists() and not force:
        # The last auto-update may have staged everything but deferred the switch.
        # Only install cached updater code if the current manifest authenticates its contents.
        if ctl_info and ctl_info.get("sha256"):
            cached = release_dir / "focus_ctl.py"
            if not cached.is_file() or hashlib.sha256(cached.read_bytes()).hexdigest() != str(
                ctl_info["sha256"]
            ).strip().lower():
                raise ChecksumMismatchError("Cached focus_ctl.py is missing or differs from the release manifest")
            return release_dir, cached
        return release_dir, None

    wheel_info = assets.get("backend_wheel")
    if not isinstance(wheel_info, dict) or not wheel_info.get("url"):
        raise FocusCtlError("Manifest missing assets.backend_wheel")
    app_info = select_macos_app_asset(manifest)

    uv_bin = find_uv_bin()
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
        )

        app_archive_name = str(app_info.get("filename") or f"FocusNow-{version}-macos.tar.gz")
        app_archive_path = download_and_verify(
            str(app_info["url"]),
            downloads_dir / app_archive_name,
            app_info.get("sha256"),
            base_url=manifest_base_url,
        )

        if ctl_info and ctl_info.get("url"):
            staged_ctl_path = download_and_verify(
                str(ctl_info["url"]),
                staging_dir / "focus_ctl.py",
                ctl_info.get("sha256"),
                base_url=manifest_base_url,
            )

        # Build isolated Python 3.12 venv and install wheel
        backend_dir = staging_dir / "backend"
        venv_dir = backend_dir / ".venv"
        backend_dir.mkdir(parents=True, exist_ok=True)

        venv_cmd = [uv_bin, "venv", "--relocatable", "--python", "3.12", str(venv_dir)]
        venv_res = subprocess.run(venv_cmd, capture_output=True, text=True)
        if venv_res.returncode != 0:
            # Fallback to any uv-managed >=3.12 interpreter if exact 3.12 tag differs
            venv_res = subprocess.run(
                [uv_bin, "venv", "--relocatable", "--python", ">=3.12", str(venv_dir)],
                capture_output=True,
                text=True,
            )
            if venv_res.returncode != 0:
                raise FocusCtlError(f"uv venv failed: {venv_res.stderr.strip() or venv_res.stdout.strip()}")

        pip_cmd = [uv_bin, "pip", "install", "--python", str(venv_dir / "bin" / "python"), str(wheel_path)]
        pip_res = subprocess.run(pip_cmd, capture_output=True, text=True)
        if pip_res.returncode != 0:
            raise FocusCtlError(
                f"uv pip install wheel failed: {pip_res.stderr.strip() or pip_res.stdout.strip()}"
            )

        focus_serve_bin = venv_dir / "bin" / "focus-serve"
        if not focus_serve_bin.exists():
            raise FocusCtlError(f"Installed wheel missing focus-serve entrypoint at {focus_serve_bin}")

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
        "EnvironmentVariables": {
            "PATH": runtime_path,
            "FOCUS_NOW_HOME": str(paths.home),
            "FOCUS_NOW_DIST_REPO": str(updater_cfg.get("dist_repo") or paths.dist_repo),
        },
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
        _launchctl_bootstrap_and_kickstart(
            _plist_path(paths, UPDATER_LABEL),
            UPDATER_LABEL,
            kickstart=False,
            reload_plist=True,
        )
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
        open_id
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
                    "# Stage 2 AI Judge 配置（本机豆包工作 CLI，免研发网络权限与 API Key）",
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
        llm_path.write_text(llm_yaml, encoding="utf-8")
        written["llm.yaml"] = "created"
    else:
        written["llm.yaml"] = "preserved"

    if force or not paths.updater_config_file.exists():
        save_updater_config(paths, load_updater_config(paths))
        written["updater.yaml"] = "created"
    else:
        written["updater.yaml"] = "preserved"

    return written


def cmd_install(args: argparse.Namespace) -> int:
    paths = resolve_paths(args.dist_repo)
    paths.ensure_base_dirs()

    manifest_url = resolve_manifest_url(
        paths,
        manifest_url=args.manifest_url,
        version=args.version,
    )
    manifest, resolved_url = fetch_manifest(manifest_url)
    target_version = manifest["version"]

    append_updater_log(paths, f"install started: target=v{target_version}, manifest={resolved_url}")
    release_dir, staged_ctl = stage_release(paths, manifest, resolved_url, force=args.force)
    atomic_symlink(release_dir, paths.current_link)
    _self_update_ctl(paths, staged_ctl)

    # Ensure default configs exist without overwriting existing personalized files
    init_default_configs(paths, llm_provider="auto", force=False)

    use_launchd = (not args.no_launchagents) and platform.system() == "Darwin"
    if use_launchd:
        write_launchagent_plists(paths)

    if not args.no_start:
        start_services(
            paths,
            use_launchagents=use_launchd,
            start_client=not args.no_client,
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
    print(json.dumps({"ok": True, "action": "install", "version": target_version, "home": str(paths.home)}, ensure_ascii=False))
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    paths = resolve_paths(args.dist_repo)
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
        manifest_url = resolve_manifest_url(
            paths,
            manifest_url=args.manifest_url,
            version=args.version,
        )
        try:
            manifest, resolved_url = fetch_manifest(manifest_url)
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

        append_updater_log(paths, f"update staging: {current_ver} -> {target_ver}")
        release_dir, staged_ctl = stage_release(paths, manifest, resolved_url, force=args.force)

        # Defer silent restart while an alert capsule is actively visible on screen
        client_health_before = http_get_json(paths.client_health_url, timeout=1.5)
        client_was_running = bool(client_health_before and client_health_before.get("ok") is True)
        if args.auto and updater_cfg.get("defer_on_active_capsule", True) and not args.force:
            defer_retries = max(0, int(args.defer_retries))
            defer_wait = max(0.0, float(args.defer_wait_seconds))
            attempt = 0
            while client_health_before and client_health_before.get("has_active_alert") is True:
                if attempt >= defer_retries:
                    append_updater_log(
                        paths,
                        f"update deferred: active capsule visible after {defer_retries} retries (staged v{target_ver})",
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
    paths = resolve_paths(args.dist_repo)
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

    llm_configured = config_files["llm.yaml"]
    overall_ready = bool(
        uv_path
        and installed_ver
        and lark_info["user_ready"]
        and llm_configured
        and all(config_files.values())
        and backend_health
        and backend_health.get("ok") is True
        and client_health
        and client_health.get("ok") is True
    )

    report = {
        "ok": overall_ready,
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
    paths = resolve_paths(args.dist_repo)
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


def cmd_test_capsule(_args: argparse.Namespace) -> int:
    paths = resolve_paths()
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    msg_id = f"om_welcome_{int(time.time())}"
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
    resp = http_post_json(paths.backend_ingest_url, payload, timeout=5.0)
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="focus-ctl",
        description="Focus-Now deterministic installer, service manager, and silent auto-updater.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_install = sub.add_parser("install", help="Install Focus-Now from release manifest.")
    p_install.add_argument("--version", default=None, help="Specific SemVer version (default: latest release).")
    p_install.add_argument("--manifest-url", default=None, help="Override manifest.json URL or local path.")
    p_install.add_argument("--dist-repo", default=None, help=f"GitHub dist repo (default: {DEFAULT_DIST_REPO}).")
    p_install.add_argument("--force", action="store_true", help="Reinstall target release even if cached.")
    p_install.add_argument("--no-launchagents", action="store_true", help="Do not register macOS LaunchAgents.")
    p_install.add_argument("--no-start", action="store_true", help="Install files without starting services.")
    p_install.add_argument("--no-client", action="store_true", help="Skip starting FocusNow.app.")
    p_install.set_defaults(func=cmd_install)

    p_update = sub.add_parser("update", help="Check and apply release update with automatic rollback.")
    p_update.add_argument("--auto", action="store_true", help="Run in background auto-update mode.")
    p_update.add_argument("--force", action="store_true", help="Force reinstall even if already at same version.")
    p_update.add_argument("--version", default=None, help="Target specific SemVer version.")
    p_update.add_argument("--manifest-url", default=None, help="Override manifest.json URL or local path.")
    p_update.add_argument("--dist-repo", default=None, help="Override GitHub dist repo.")
    p_update.add_argument("--no-launchagents", action="store_true", help="Use direct process restart mode.")
    p_update.add_argument("--no-client", action="store_true", help="Skip restarting FocusNow.app.")
    p_update.add_argument("--defer-retries", type=int, default=3, help="Retries when capsule is active.")
    p_update.add_argument("--defer-wait-seconds", type=float, default=20.0, help="Wait seconds per deferral retry.")
    p_update.set_defaults(func=cmd_update)

    p_rollback = sub.add_parser("rollback", help="Roll back to the previous cached release.")
    p_rollback.add_argument("--version", default=None, help="Specific cached version to roll back to.")
    p_rollback.add_argument("--dist-repo", default=None, help="Override dist repo.")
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
    p_init.add_argument("--dist-repo", default=None, help="Override GitHub dist repo.")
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
    except FocusCtlError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
