#!/usr/bin/env bash
# Bootstrap using macOS system tools only. All subsequent work belongs to setup.
set -euo pipefail
umask 077
if [[ "$(uname -s)" != Darwin ]] || (( $(sw_vers -productVersion | cut -d. -f1) < 13 )); then
  echo "[Focus-Now] 需要 macOS 13 或更高版本。" >&2
  exit 1
fi
arch="$(uname -m)"
if [[ "$(sysctl -in hw.optional.arm64 2>/dev/null || true)" == 1 ]]; then arch=arm64; fi
case "$arch" in arm64|x86_64) ;; *) echo "不支持的架构 $arch" >&2; exit 1 ;; esac

default_portal_base="https://richard-zeng.github.io/focus-now-release"
base="${FOCUS_NOW_PORTAL_BASE:-${FOCUS_NOW_MIRROR_BASE:-$default_portal_base}}"
export FOCUS_NOW_PORTAL_BASE="${base%/}" FOCUS_NOW_HOME="${FOCUS_NOW_HOME:-$HOME/.focus-now}"
manifest="${FOCUS_NOW_MANIFEST_URL:-$FOCUS_NOW_PORTAL_BASE/releases/latest/manifest.json}"
runtime="$FOCUS_NOW_HOME/runtime"
mkdir -p "$runtime"
tmp="$(mktemp -d "$runtime/.bootstrap.XXXXXXXX")"
completed=0
cleanup() {
  local rc=$?
  rm -rf -- "$tmp"
  # macOS Bash 3.2 can report zero for an expansion error before setup.
  if (( rc == 0 && completed == 0 )); then rc=1; fi
  exit "$rc"
}
trap cleanup EXIT

fetch() {
  curl -fsSL --proto '=https,file' --proto-redir '=https' --retry 3 --retry-delay 1 \
    --connect-timeout 10 --max-time 180 "$1" -o "$2" || {
      echo "[Focus-Now] 下载失败，请检查网络连接后重试。" >&2
      return 1
    }
}
field() { /usr/bin/plutil -extract "$1" raw -o - "$tmp/manifest.json"; }
verified() {
  local url expected actual
  url="$(field "$1.url")"
  expected="$(field "$1.sha256")"
  [[ "$url" =~ ^([a-zA-Z0-9_.-]+|https://[A-Za-z0-9._/-]+)$ && "$expected" =~ ^[0-9a-f]{64}$ ]] || return 1
  if [[ "$url" == https://* ]]; then
    fetch "$url" "$2"
  else
    fetch "${manifest%/*}/$url" "$2"
  fi
  actual="$(/usr/bin/openssl dgst -sha256 -r "$2" | cut -d' ' -f1)"
  if [[ "$actual" != "$expected" ]]; then
    echo "[Focus-Now] $1 校验失败，已停止安装。" >&2
    return 1
  fi
}

echo "[Focus-Now] 正在获取安装清单…"
fetch "$manifest" "$tmp/manifest.json"
version="$(field version)"
if [[ -n "${FOCUS_NOW_VERSION:-}" && "${FOCUS_NOW_VERSION#v}" != "$version" ]]; then
  echo "[Focus-Now] 发布版本与指定版本不一致。" >&2; exit 1
fi
key="assets.runtime.$arch.python"
sha="$(field "$key.sha256")"
[[ "$sha" =~ ^[0-9a-f]{64}$ ]]
dir="$runtime/python-$sha"
py="$dir/python/bin/python3.12"
if [[ ! -x "$py" ]]; then
  echo "[Focus-Now] 准备独立 Python 运行环境…"
  verified "$key" "$tmp/python.tar.gz"
  mkdir "$tmp/python"
  tar -xzf "$tmp/python.tar.gz" -C "$tmp/python"
  "$tmp/python/python/bin/python3.12" -I -c 'import ssl, lzma, sys; assert sys.version_info[:2] == (3, 12)'
  if [[ ! -d "$dir" ]]; then mv "$tmp/python" "$dir"; fi
fi
verified assets.focus_ctl "$tmp/focus_ctl.py"
echo "[Focus-Now] 正在安装 v${version}，遇到授权弹窗请按提示操作。"
"$py" -I "$tmp/focus_ctl.py" setup --manifest-url "$manifest" --version "$version" \
  --portal-base "$FOCUS_NOW_PORTAL_BASE" --auth-timeout "${FOCUS_NOW_AUTH_TIMEOUT:-300}" "$@"
completed=1
echo "[Focus-Now] 安装完成。点击菜单栏护盾调整专注模式或特别关注人。"
