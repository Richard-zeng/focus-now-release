---
name: focus-now-setup
description: Install, configure, troubleshoot, customize, update, or uninstall Focus-Now (macOS personal Feishu attention shield). Use whenever the user asks to install Focus-Now, fix Feishu/LLM configuration, customize profile or VIP rules, check status/logs, force an update or rollback, toggle 12-hour auto-updates, or uninstall Focus-Now.
---

# Focus-Now 安装与运维 Skill

你正在帮助用户在 **macOS（13+，支持 Apple Silicon 与 Intel）** 上安装、配置或维护 **Focus-Now 注意力护盾**。

## 核心原则（必须严格遵守）

1. **连续执行到底，绝不在中间步骤停顿**：只要用户发起了安装请求，必须从下载到启动、体检 `READY` 并弹出欢迎胶囊**一气呵成**。严禁在检查完 macOS 版本、`uv` 或现有配置后停下来向用户汇报，也**严禁自己提前手动探测 GitHub Release 失败就放弃或索要其他链接**。
2. **沙箱工具直接申请宿主机网络与桌面执行权限**：若你运行在带网络/文件沙箱的 AI 工具（如 Codex / Claude Code 等）中，下载安装包、执行 `focus-ctl install` / `focus-ctl setup` / `npm install` / `launchctl` 时，请**直接申请宿主机网络与本地桌面执行权限**，绝不要把沙箱断网误判为源站不可用。
3. **多源镜像自动回退（不要只盯 GitHub Release）**：`focus-ctl install` 内置四级自动回退（用户指定 `FOCUS_NOW_MIRROR_BASE` 同源镜像 → GitHub Pages `github.io` → `raw.githubusercontent.com` → GitHub Release）+ `/usr/bin/curl` 与国内 PyPI / Python 镜像兜底，且所有安装包均强制 SHA-256 校验。
4. **授权弹窗后自动持续等待（Pop-up & Wait）**：需要飞书只读授权或豆包工作 CLI 扫码登录时，直接运行 `~/.focus-now/bin/focus-ctl setup --auth-timeout 300`（单条命令超时请设为 `300s–600s`）。它会自动在 macOS 桌面弹出飞书授权浏览器页或「预览」二维码窗口，并在后台持续等待用户完成授权（二维码过期自动刷新），授权通过后**自动继续**完成配置写入、服务启动与欢迎胶囊验证，**不需要结束本轮让用户手动回复「已授权」**。
5. **绝不覆盖个人配置**：用户配置位于 `~/.focus-now/config/`，日志位于 `~/.focus-now/data/`，程序版本位于 `~/.focus-now/releases/`（通过 `~/.focus-now/current` 原子软链切换）。所有安装、启停、更新、回滚均委托给 `~/.focus-now/bin/focus-ctl`。
6. **只读边界与隐私防弹窗铁律**：Focus-Now 对飞书全程只读，禁止明文打印任何密钥或 Token；**绝对禁止**执行 `find ~`、`find /Users`、`ls -R ~`、`grep -r ~`、`mdfind` 等遍历 `$HOME` 的命令（会触发 macOS `~/Music` / `~/Pictures` / `~/Documents` 等隐私权限弹窗）。环境探测只允许调用 `~/.focus-now/bin/focus-ctl doctor --json` 或精准检查单个已知路径。

默认公开分发库：`Richard-zeng/focus-now-release`（可通过 `FOCUS_NOW_DIST_REPO` 覆盖；若口令中带同源镜像地址，请同时设置 `FOCUS_NOW_MIRROR_BASE`）。

---

## 工作流 A：首次安装（端到端 3 步连续执行）

### 第 1 步：多源引导 `uv`、`focus-ctl` 并安装预编译 Release（零 Xcode 依赖）

确认系统为 macOS（`uname -s == Darwin`）后，直接执行以下连续命令（若用户口令给了 `FOCUS_NOW_MIRROR_BASE`，先 export 该环境变量）：

```bash
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$HOME/.npm-global/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
DIST_REPO="${FOCUS_NOW_DIST_REPO:-Richard-zeng/focus-now-release}"
MIRROR_BASE="${FOCUS_NOW_MIRROR_BASE:-}"
MIRROR_BASE="${MIRROR_BASE%/}"
REPO_OWNER_LOWER="$(printf '%s' "${DIST_REPO%%/*}" | tr '[:upper:]' '[:lower:]')"
REPO_NAME="${DIST_REPO#*/}"
PAGES_BASE="https://${REPO_OWNER_LOWER}.github.io/${REPO_NAME}"
RAW_BASE="https://raw.githubusercontent.com/${DIST_REPO}/main"

if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh || (command -v brew >/dev/null 2>&1 && brew install uv)
fi

download_ctl() {
  local rel="$1" dest="$2" url
  local urls=()
  [[ -n "$MIRROR_BASE" ]] && urls+=("${MIRROR_BASE}/${rel}")
  urls+=("${PAGES_BASE}/${rel}" "${RAW_BASE}/${rel}")
  for url in "${urls[@]}"; do
    if curl -fsSL --retry 2 --retry-delay 1 --connect-timeout 10 --max-time 30 "$url" -o "${dest}.tmp"; then
      mv -f "${dest}.tmp" "$dest"
      return 0
    fi
  done
  rm -f "${dest}.tmp"
  return 1
}

mkdir -p ~/.focus-now/bin
download_ctl "bin/focus-ctl" ~/.focus-now/bin/focus-ctl
download_ctl "bin/focus_ctl.py" ~/.focus-now/bin/focus_ctl.py
chmod +x ~/.focus-now/bin/focus-ctl ~/.focus-now/bin/focus_ctl.py

INSTALL_ARGS=(install --no-start --dist-repo "$DIST_REPO")
[[ -n "$MIRROR_BASE" ]] && INSTALL_ARGS+=(--mirror-base "$MIRROR_BASE")
~/.focus-now/bin/focus-ctl "${INSTALL_ARGS[@]}"
```

> 说明：`focus-ctl install` 会自动按 `FOCUS_NOW_MIRROR_BASE` → GitHub Pages → `raw.githubusercontent.com` → GitHub Release 顺序拉取并 SHA-256 校验 `manifest.json`、后端 wheel 与通用架构 `FocusNow.app`，并在 PyPI / Python 下载失败时自动切换国内镜像。完成后立即进入第 2 步，**不要停下**。

### 第 2 步：一键连续完成授权弹窗等待、模型配置、开机自启与欢迎胶囊

直接运行（给足 `300s–600s` 命令执行超时，切勿中途打断）：

```bash
~/.focus-now/bin/focus-ctl setup --auth-timeout 300
```

该命令全程幂等并自动完成以下全部环节：
1. **飞书 4 个只读 IM Scope 授权**（`im:chat:read`、`im:message:readonly`、`im:message.p2p_msg:get_as_user`、`im:message.group_msg:get_as_user`）：
   - 已就绪则直接跳过；缺少 `@larksuite/cli` 自动安装（含国内 npm 镜像与无 `sudo` 的 `~/.npm-global` 兜底）；
   - 未绑定应用或未授权时，自动调用 `open` 在桌面浏览器弹出飞书授权页，并持续轮询等待用户点击「同意授权」，授权生效后自动继续。
2. **Stage 2 判定大模型配置（默认豆包工作 CLI，免研发权限与 API Key）**：
   - Apple Silicon（`arm64`）上已登录直接复用；未安装则自动从公网源安装 `@bytedance/doubao-cli`；
   - 未登录时自动执行 `doubao login --qr=png` 并在桌面「预览」弹出高清二维码持续等待扫码（60 秒过期会自动刷新重弹），扫码通过后自动写入 `llm.yaml`。
   - **不要主动探测或引导安装 `traex`**；如用户明确要求切换 `traex` 且遇到 `403`，属于缺少研发网络权限，直接改用豆包工作 CLI 即可，切勿引导联系 IT 服务台。
3. **身份同步、3 个 LaunchAgent 开机自启、双端健康校验与欢迎胶囊**：
   - 自动写入通用中性模板并同步飞书 `user_name` / `feishu_open_id`、启动后端与 `FocusNow.app`、触发右上角欢迎胶囊验证。

**异常分流（仅当 `focus-ctl setup` 返回非 0 时按 JSON `status` 处理）**：
- 若命令因宿主工具默认超时被中断：直接**再次运行** `~/.focus-now/bin/focus-ctl setup --auth-timeout 300`（全程幂等，已完成步骤自动跳过，继续等待未完成授权）。
- 若返回 `status: "auth_required"`（无桌面弹窗权限，如纯无头终端）或 `status: "auth_timeout"`：
  - 将输出里的 `verification_url` / `console_url` 原样展示在前、二维码图片（`qr_path`，无图能力时用 `lark-cli auth qrcode "<url>" --ascii`）展示在后，提示用户完成授权后回复「已授权」，随后你重跑 `~/.focus-now/bin/focus-ctl setup --auth-timeout 300` 完成收尾。
- 若返回 `status: "needs_openai_config"`（例如 Intel Mac 且无 `traex`）：
  - 仅此时向用户索要 `base_url`（如 `https://api.deepseek.com/v1` 或合规模型网关）、`model` 和 `api_key`，切勿在回复中回显 `api_key`，然后执行：
    ```bash
    ~/.focus-now/bin/focus-ctl setup \
      --llm-provider openai \
      --base-url "<BASE_URL>" \
      --model "<MODEL>" \
      --api-key "<API_KEY>"
    ```

### 第 3 步：安装本地常驻运维 Skill、复核体检并汇报

1. 多源回退写入本机通用 Skill 目录（若 `~/.codex/skills` 或 `~/.claude/skills` 已存在也一并同步），并复核 `~/.focus-now/bin/focus-ctl doctor` 为 `READY`：
   ```bash
   DIST_REPO="${FOCUS_NOW_DIST_REPO:-Richard-zeng/focus-now-release}"
   MIRROR_BASE="${FOCUS_NOW_MIRROR_BASE:-}"
   MIRROR_BASE="${MIRROR_BASE%/}"
   REPO_OWNER_LOWER="$(printf '%s' "${DIST_REPO%%/*}" | tr '[:upper:]' '[:lower:]')"
   REPO_NAME="${DIST_REPO#*/}"
   mkdir -p ~/.agents/skills/focus-now-setup
   for url in \
     ${MIRROR_BASE:+"${MIRROR_BASE}/SKILL.md"} \
     "https://${REPO_OWNER_LOWER}.github.io/${REPO_NAME}/SKILL.md" \
     "https://raw.githubusercontent.com/${DIST_REPO}/main/skills/focus-now-setup/SKILL.md"; do
     if curl -fsSL --retry 2 --connect-timeout 10 --max-time 20 "$url" -o ~/.agents/skills/focus-now-setup/SKILL.md.tmp; then
       mv -f ~/.agents/skills/focus-now-setup/SKILL.md.tmp ~/.agents/skills/focus-now-setup/SKILL.md
       break
     fi
   done
   rm -f ~/.agents/skills/focus-now-setup/SKILL.md.tmp
   for extra_root in ~/.codex/skills ~/.claude/skills; do
     if [[ -d "$extra_root" ]]; then
       mkdir -p "$extra_root/focus-now-setup"
       cp ~/.agents/skills/focus-now-setup/SKILL.md "$extra_root/focus-now-setup/SKILL.md"
     fi
   done
   ~/.focus-now/bin/focus-ctl doctor
   ```
2. **固定交付输出（全部顺利且体检为 `READY` 时必须按此精简结构汇报）**：
   只要安装与体检全部通过，你的最终回复**必须**完整保留以下板块（仅替换 `<VERSION>`、`<FEISHU_SUMMARY>`、`<LLM_SUMMARY>` 为本次真实状态；若 `setup` 返回了 `warnings`，在末尾简短附带提示）：

   ```markdown
   **Focus-Now v<VERSION> 已安装并启动（体检 READY）。**

   - **当前配置**：<FEISHU_SUMMARY>；模型：<LLM_SUMMARY>；已开启开机自启与每 12 小时静默更新（失败自动回滚，不覆盖个人配置）。
   - **日常效果**：重要飞书消息在右上角以暗色毛玻璃胶囊弹出 AI 摘要（打字不抢焦点、正在看飞书时不弹、同会话连发折叠为 `+N 条进展`）；闲聊、广播和免打扰群静默放过，不造第二个收件箱。

   ### 怎么用

   - **顶部菜单栏「护盾图标」**：
     - **专注模式**：`常规`（`P0` + `P1` 弹窗）/ `深度专注`（仅 `P0` 故障穿透）/ `暂停`（全静默）
     - **动态当前任务**：填一句临时规则（如「写方案 2h，除线上故障外不打扰」），点 `设为 1h` / `设为 2h` 到期自动清除
     - **特别关注人**：输入姓名回车添加（逗号可批量），私聊与 `@我` 优先放行
   - **悬浮胶囊按钮**（刚弹出的欢迎提醒点「知道了」即可收起）：
     - **跳转飞书 ↗**：直达原消息并收起；**原文**：看完整内容与理由；**知道了**：收起（群聊顺带静默该群 10 分钟，`P0` 仍穿透）；**稍后**：定时或专注结束再提醒；**误报**：记录优化

   ### 建议下一步

   1. 建议调轻或关闭飞书系统横幅通知，专注期放心交给 Focus-Now 守门。
   2. 已装好常驻运维 Skill，随时直接跟我说即可操作：
      - 定制画像：「帮我定制 Focus-Now 画像，我负责 XX 项目，关注 XX，屏蔽 XX 群」
      - 日常运维：「把 XX 加到 Focus-Now 关注人」「检查 Focus-Now 状态」「立即更新」「卸载 Focus-Now」
   ```

---

## 工作流 B：日常定制画像与规则

当用户说「帮我定制 Focus-Now 画像」「加几个关注人」「屏蔽某个群」「某某消息不该弹」时：

1. 读取 `~/.focus-now/config/profile.yaml` 与 `~/.focus-now/config/rules.yaml`。
2. 根据用户描述精准更新对应字段（`role`、`core_projects`、`kpis_and_focus`、`watched_topics`、`ignored_topics`、`extra_instructions`、`vip_senders`、`muted_bots`、`chat_rules`、`keyword_rules`）。
3. 提醒用户也可在顶部菜单栏面板直接增删「特别关注人」与切换专注模式。
4. 用 `~/.focus-now/bin/focus-ctl restart`（或校验 `~/.focus-now/bin/focus-ctl status`）确保配置校验通过无语法错误。

---

## 工作流 C：更新、回滚、排障与卸载速查

| 用户意图 | 执行命令 |
| :--- | :--- |
| 查看运行状态与当前版本 | `~/.focus-now/bin/focus-ctl status` |
| 全面环境与飞书/LLM 体检 | `~/.focus-now/bin/focus-ctl doctor` |
| 续跑授权与初始化引导 | `~/.focus-now/bin/focus-ctl setup` |
| 立即检查并更新到最新版 | `~/.focus-now/bin/focus-ctl update` |
| 回滚到上一稳定版本 | `~/.focus-now/bin/focus-ctl rollback` |
| 关闭 / 开启每 12 小时自动更新 | `~/.focus-now/bin/focus-ctl auto-update off` / `on` |
| 重启护盾前后端 | `~/.focus-now/bin/focus-ctl restart` |
| 弹出测试胶囊验证 UI | `~/.focus-now/bin/focus-ctl test-capsule` |
| 查看后端或更新器最近日志 | `tail -n 60 ~/.focus-now/data/backend.stderr.log` / `~/.focus-now/data/updater.log` |
| 卸载（保留个人配置） | `~/.focus-now/bin/focus-ctl uninstall` |
| 彻底卸载（含清空个人配置与日志） | `~/.focus-now/bin/focus-ctl uninstall --purge-config` |
