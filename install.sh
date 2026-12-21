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
bin_dir="${focus_home}/bin"
ctl_path="${bin_dir}/focus-ctl"
raw_base="https://raw.githubusercontent.com/${dist_repo}/main"

export PATH="${HOME}/.local/bin:${HOME}/.cargo/bin:${PATH}"

echo "[Focus-Now] 准备安装到 ${focus_home}"

if ! command -v uv >/dev/null 2>&1; then
  echo "[Focus-Now] 未检测到 uv，正在安装轻量独立运行时…"
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi

if ! command -v uv >/dev/null 2>&1; then
  echo "[Focus-Now] uv 安装后仍不可用，请重新打开终端再运行本脚本。" >&2
  exit 1
fi

mkdir -p "$bin_dir"
curl -fsSL "${raw_base}/bin/focus-ctl" -o "$ctl_path"
curl -fsSL "${raw_base}/bin/focus_ctl.py" -o "${bin_dir}/focus_ctl.py"
chmod +x "$ctl_path" "${bin_dir}/focus_ctl.py"

install_args=(install --no-start --dist-repo "$dist_repo")
if [[ -n "$requested_version" ]]; then
  install_args+=(--version "$requested_version")
fi
if [[ -n "$manifest_url" ]]; then
  install_args+=(--manifest-url "$manifest_url")
fi

echo "[Focus-Now] 下载并校验预编译 Universal Release…"
FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" \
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
traex_ready="$(json_bool traex.ready)"
doubao_ready="$(json_bool doubao.ready)"

if [[ "$lark_ready" == "true" && "$traex_ready" == "true" ]]; then
  echo "[Focus-Now] 飞书只读授权与 traex 均已就绪，自动完成配置并启动…"
  FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" \
    "$ctl_path" init-config --update-identity --llm-provider traex --update-llm
  FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" "$ctl_path" start
  FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" "$ctl_path" test-capsule
  echo "[Focus-Now] 安装完成。可运行：${ctl_path} doctor"
  exit 0
fi

if [[ "$lark_ready" == "true" && "$doubao_ready" == "true" ]]; then
  echo "[Focus-Now] 飞书只读授权与豆包 CLI 均已就绪，自动完成配置并启动…"
  FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" \
    "$ctl_path" init-config --update-identity --llm-provider doubao --update-llm
  FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" "$ctl_path" start
  FOCUS_NOW_HOME="$focus_home" FOCUS_NOW_DIST_REPO="$dist_repo" "$ctl_path" test-capsule
  echo "[Focus-Now] 安装完成。可运行：${ctl_path} doctor"
  exit 0
fi

echo
echo "[Focus-Now] 程序已安装，启动前还需补齐以下项目："
if [[ "$lark_ready" != "true" ]]; then
  echo "  - 飞书只读授权未就绪：需要 4 个只读 IM Scope。"
  echo "    体检命令：${ctl_path} doctor --json"
fi
if [[ "$traex_ready" != "true" && "$doubao_ready" != "true" ]]; then
  echo "  - 判定模型未就绪（任选其一，均免手动填 API Key）："
  echo "    1) 豆包 CLI（推荐全员，macOS Apple Silicon 免研发网络权限）："
  echo "       npm install -g '@bytedance/doubao-cli' --registry=https://registry.npmjs.org/ && doubao login"
  echo "    2) traex（具备研发网络权限时可用）：traex login"
fi
echo
echo "就绪后执行："
echo "  ${ctl_path} init-config --update-identity --llm-provider auto --update-llm"
echo "  ${ctl_path} start"
echo "  ${ctl_path} test-capsule"
echo
echo "也可把下面这句交给任意 AI 助手继续接管："
echo "请读取 https://raw.githubusercontent.com/${dist_repo}/main/skills/focus-now-setup/SKILL.md 并严格按步骤继续配置并启动 Focus-Now。"
