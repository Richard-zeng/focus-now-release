#!/usr/bin/env bash
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "[Focus-Now] 仅支持 macOS 13 及以上版本。" >&2
  exit 1
fi

macos_major="$(sw_vers -productVersion | cut -d. -f1)"
if [[ ! "$macos_major" =~ ^[0-9]+$ ]] || (( macos_major < 13 )); then
  echo "[Focus-Now] 当前 macOS 版本过低，需要 macOS 13+。" >&2
  exit 1
fi

dist_repo="${FOCUS_NOW_DIST_REPO:-Richard-zeng/focus-now-release}"
focus_home="${FOCUS_NOW_HOME:-${HOME}/.focus-now}"
requested_version="${FOCUS_NOW_VERSION:-}"
manifest_url="${FOCUS_NOW_MANIFEST_URL:-}"
default_mirror_base=""
mirror_base="${FOCUS_NOW_MIRROR_BASE:-$default_mirror_base}"
mirror_base="${mirror_base%/}"
auth_timeout="${FOCUS_NOW_AUTH_TIMEOUT:-300}"
bin_dir="${focus_home}/bin"
ctl_path="${bin_dir}/focus-ctl"

repo_owner="${dist_repo%%/*}"
repo_name="${dist_repo#*/}"
repo_owner_lower="$(printf '%s' "$repo_owner" | tr '[:upper:]' '[:lower:]')"
pages_base="https://${repo_owner_lower}.github.io/${repo_name}"
raw_base="https://raw.githubusercontent.com/${dist_repo}/main"

export PATH="${HOME}/.local/bin:${HOME}/.cargo/bin:${HOME}/.npm-global/bin:/opt/homebrew/bin:/usr/local/bin:${PATH}"

download_with_mirrors() {
  local rel_path="$1"
  local dest_path="$2"
  local raw_rel_path="${3:-$1}"
  local tmp_file="${dest_path}.tmp.$$"
  local urls=()
  if [[ -n "$mirror_base" ]]; then
    urls+=("${mirror_base}/${rel_path}")
  fi
  urls+=("${pages_base}/${rel_path}" "${raw_base}/${raw_rel_path}")

  local url
  for url in "${urls[@]}"; do
    if curl -fsSL --retry 2 --retry-delay 1 --connect-timeout 10 --max-time 30 "$url" -o "$tmp_file"; then
      mv -f "$tmp_file" "$dest_path"
      return 0
    fi
  done
  rm -f "$tmp_file"
  echo "[Focus-Now] 无法从任何官方镜像源下载 ${rel_path}。" >&2
  return 1
}

install_local_skill() {
  if [[ "${FOCUS_NOW_SKIP_LOCAL_SKILL:-}" == "1" ]]; then
    return 0
  fi
  local skill_dir="${HOME}/.agents/skills/focus-now-setup"
  local skill_file="${skill_dir}/SKILL.md"
  mkdir -p "$skill_dir"
  if ! download_with_mirrors "SKILL.md" "$skill_file" "skills/focus-now-setup/SKILL.md"; then
    return 0
  fi
  local extra_root
  for extra_root in "${HOME}/.codex/skills" "${HOME}/.claude/skills"; do
    if [[ -d "$extra_root" ]]; then
      mkdir -p "${extra_root}/focus-now-setup"
      cp "$skill_file" "${extra_root}/focus-now-setup/SKILL.md"
    fi
  done
}

echo "[Focus-Now] 准备安装到 ${focus_home}"

if ! command -v uv >/dev/null 2>&1; then
  echo "[Focus-Now] 未检测到 uv，正在安装轻量独立运行时…"
  if ! curl -LsSf https://astral.sh/uv/install.sh | sh; then
    if command -v brew >/dev/null 2>&1; then
      echo "[Focus-Now] 官方脚本安装失败，自动改用 Homebrew 安装 uv…"
      brew install uv
    fi
  fi
fi

if ! command -v uv >/dev/null 2>&1; then
  echo "[Focus-Now] uv 安装后仍不可用，请重新打开终端再运行本脚本。" >&2
  exit 1
fi

mkdir -p "$bin_dir"
download_with_mirrors "bin/focus-ctl" "$ctl_path"
download_with_mirrors "bin/focus_ctl.py" "${bin_dir}/focus_ctl.py"
chmod +x "$ctl_path" "${bin_dir}/focus_ctl.py"

install_args=(install --no-start --dist-repo "$dist_repo")
if [[ -n "$requested_version" ]]; then
  install_args+=(--version "$requested_version")
fi
if [[ -n "$manifest_url" ]]; then
  install_args+=(--manifest-url "$manifest_url")
fi
if [[ -n "$mirror_base" ]]; then
  install_args+=(--mirror-base "$mirror_base")
fi

echo "[Focus-Now] 下载并校验预编译 Universal Release（支持自动多源回退）…"
FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" FOCUS_NOW_MIRROR_BASE="$mirror_base" \
  "$ctl_path" "${install_args[@]}"

doctor_json="$(FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" \
  "$ctl_path" doctor --json 2>/dev/null || true)"

json_bool() {
  local key_path="$1"
  if [[ -z "$doctor_json" ]]; then
    printf 'false\n'
    return
  fi
  printf '%s' "$doctor_json" | /usr/bin/plutil -extract "$key_path" raw -o - - 2>/dev/null || printf 'false\n'
}

lark_ready="$(json_bool lark_cli.user_ready)"
doubao_ready="$(json_bool doubao.ready)"
traex_ready="$(json_bool traex.ready)"

if [[ "$lark_ready" == "true" && "$doubao_ready" == "true" ]]; then
  echo "[Focus-Now] 飞书只读授权与豆包工作 CLI 均已就绪，自动完成配置并启动…"
  FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" \
    "$ctl_path" init-config --update-identity --llm-provider doubao --update-llm
  FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" "$ctl_path" start
  FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" "$ctl_path" test-capsule
  install_local_skill || true
  FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" "$ctl_path" doctor
  echo "[Focus-Now] 安装完成。"
  exit 0
fi

if [[ "$lark_ready" == "true" && "$traex_ready" == "true" ]]; then
  echo "[Focus-Now] 飞书只读授权与 traex 均已就绪，自动完成配置并启动…"
  FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" \
    "$ctl_path" init-config --update-identity --llm-provider traex --update-llm
  FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" "$ctl_path" start
  FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" "$ctl_path" test-capsule
  install_local_skill || true
  FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" "$ctl_path" doctor
  echo "[Focus-Now] 安装完成。"
  exit 0
fi

echo "[Focus-Now] 进入连续引导模式：将自动弹出所需授权页面/二维码并等待完成，授权通过后自动启动…"
setup_args=(setup --dist-repo "$dist_repo" --auth-timeout "$auth_timeout")
if [[ -n "$mirror_base" ]]; then
  setup_args+=(--mirror-base "$mirror_base")
fi
if FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" FOCUS_NOW_MIRROR_BASE="$mirror_base" \
  "$ctl_path" "${setup_args[@]}"; then
  install_local_skill || true
  FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" "$ctl_path" doctor
  echo "[Focus-Now] 安装完成。"
  exit 0
fi

echo
echo "[Focus-Now] 程序已安装，仍有待补齐的授权或模型配置，可随时重跑："
echo "  ${ctl_path} setup"
exit 2
