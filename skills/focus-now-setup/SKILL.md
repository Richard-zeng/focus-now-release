---
name: focus-now-setup
description: Install, configure, troubleshoot, customize, update, or uninstall Focus-Now (macOS personal Feishu attention shield). Use whenever the user asks to install Focus-Now, fix Feishu/LLM configuration, customize profile or VIP rules, check status/logs, force an update or rollback, toggle 12-hour auto-updates, or uninstall Focus-Now.
---

# Focus-Now 安装与运维 Skill

你正在帮助用户在 **macOS（13+，支持 Apple Silicon 与 Intel）** 上安装、配置或维护 **Focus-Now 注意力护盾**。

## 核心原则

1. **绝不覆盖个人配置**：用户配置位于 `~/.focus-now/config/`，日志位于 `~/.focus-now/data/`，程序版本位于 `~/.focus-now/releases/`（通过 `~/.focus-now/current` 原子软链切换）。所有安装与升级操作严禁破坏 `~/.focus-now/config/` 中已有内容。
2. **所有安装、启停、更新、回滚均委托给 `~/.focus-now/bin/focus-ctl`**：不要手工拼凑 `launchctl` 或替换 `.app` 目录。
3. **只读边界与凭证安全**：Focus-Now 对飞书全程只读，绝不代发消息；禁止在终端或回复中明文打印任何 `appSecret`、`accessToken` 或用户 API Key。
4. **严禁扫描或递归遍历用户主目录（macOS 防权限弹窗铁律）**：**绝对禁止**执行 `find ~`、`find /Users`、`ls -R ~`、`grep -r ~`、`mdfind` 或在 `$HOME` 下执行任何递归搜索命令。在 macOS（特别是飞书内置 AI / 桌面端 AI 沙箱中）遍历 `~` 会立刻踩进 `~/Music`、`~/Pictures`、`~/Desktop`、`~/Documents` 触发一连串系统隐私权限弹窗。所有环境探测**只允许调用 `~/.focus-now/bin/focus-ctl doctor --json`**，或精准检查单个已知路径（如 `command -v uv`、`ls -d ~/.codex/skills`）。
5. **飞书授权采用 Split-Flow**：只要命令输出 `verification_url` 或 `console_url`，必须先调用 `lark-cli auth qrcode` 生成二维码（优先 PNG `--output`，无法展示图片时加 `--ascii`），将**原始未修改 URL 在前、二维码在后**发给用户并暂停等待确认，用户回复「已授权」后再由你执行 `--device-code` 完成换取。

默认公开分发库：`Richard-zeng/focus-now-release`（如用户指定了自定义仓库，通过环境变量 `FOCUS_NOW_DIST_REPO` 覆盖）。

---

## 工作流 A：首次安装（端到端 6 步）

### 第 1 步：引导 `focus-ctl` 与 `uv`（零 Xcode 依赖）

1. 检查系统为 macOS（`uname -s == Darwin`）。
2. 若本机缺少 `uv`，安装轻量单文件 `uv`（自动管理独立 Python 3.12，无需安装 Xcode Command Line Tools）：
   ```bash
   command -v uv >/dev/null 2>&1 || curl -LsSf https://astral.sh/uv/install.sh | sh
   ```
3. 下载最新版 `focus-ctl` 与 `focus_ctl.py` 到 `~/.focus-now/bin/`：
   ```bash
   DIST_REPO="${FOCUS_NOW_DIST_REPO:-Richard-zeng/focus-now-release}"
   mkdir -p ~/.focus-now/bin
   curl -fsSL "https://raw.githubusercontent.com/${DIST_REPO}/main/bin/focus-ctl" -o ~/.focus-now/bin/focus-ctl
   curl -fsSL "https://raw.githubusercontent.com/${DIST_REPO}/main/bin/focus_ctl.py" -o ~/.focus-now/bin/focus_ctl.py
   chmod +x ~/.focus-now/bin/focus-ctl ~/.focus-now/bin/focus_ctl.py
   ```
4. 安装预编译 Release（不立即启动，待飞书与模型就绪后统一拉起）：
   ```bash
   ~/.focus-now/bin/focus-ctl install --no-start
   ```

### 第 2 步：体检环境（一次看清缺什么）

运行：
```bash
~/.focus-now/bin/focus-ctl doctor --json
```
重点查看返回 JSON 中的 `lark_cli` 与 `traex` 字段，按需走第 3 步与第 4 步（已就绪的环节直接跳过）。

### 第 3 步：飞书只读授权（`lark-cli`）

Focus-Now 需要以下 4 个最小只读 IM Scope：
- `im:chat:read`
- `im:message:readonly`
- `im:message.p2p_msg:get_as_user`
- `im:message.group_msg:get_as_user`

按 `doctor --json` 的 `lark_cli` 结果分流（若已返回 `lark_cli.path`，后续 `auth login` / `auth qrcode` 请优先直接调用该绝对路径，避免被部分宿主终端内置的同名阉割版 `lark-cli` 遮蔽）：
- **情况 1：`lark_cli.user_ready == true`**：本机飞书登录态与 4 个权限均已就绪，直接跳到第 4 步。
- **情况 2：`lark_cli.installed == false`**：
  1. 检查 `node` / `npm`；安装 `@larksuite/cli`（`npm install -g @larksuite/cli`）。
  2. 引导绑定个人应用：后台发起 `lark-cli config init --new`，读取输出里的链接，用 `lark-cli auth qrcode` 生成二维码并把原样 URL + 二维码发给用户扫码完成应用初始化，等用户回复完成后再继续执行下面的权限授权。
- **情况 3：`lark_cli.installed == true`，但 `user_ready == false`（缺权限或 Token 过期）**：
  1. 仅针对缺失权限发起 Split-Flow 授权（不要在同一轮执行 `--device-code`）：
     ```bash
     LARKSUITE_CLI_NO_UPDATE_NOTIFIER=1 LARKSUITE_CLI_NO_SKILLS_NOTIFIER=1 \
       lark-cli auth login \
       --scope "im:chat:read im:message:readonly im:message.p2p_msg:get_as_user im:message.group_msg:get_as_user" \
       --no-wait --json
     ```
  2. 提取 `verification_url` 与 `device_code`，执行：
     ```bash
     lark-cli auth qrcode "<verification_url>" --output ./focus_now_feishu_qr.png
     ```
     （若当前对话界面不支持展示本地图片，改用 `--ascii` 展示终端二维码）。
  3. 原样展示 `verification_url` 和二维码，**明确告知用户**：「请扫码或打开链接点击同意授权，完成后回复我“已授权”，我继续为你完成剩余配置。」然后结束本轮等待。
  4. 用户确认后，由你执行：
     ```bash
     lark-cli auth login --device-code "<device_code>" --json
     ```
     若输出提示 `refresh_token_issued: false`，友好提醒用户在开发者后台安全设置页开启「刷新 user_access_token」并发布版本，否则约 2 小时需重登；若报错 `missing_scopes` 且带 `console_url`，同样为 `console_url` 生成二维码请用户开通权限并发布版本后重跑本步。
  5. 删除临时二维码文件 `rm -f ./focus_now_feishu_qr.png`。

### 第 4 步：Stage 2 判定大模型配置（优先复用 `traex`）

**直接读取第 2 步 `doctor --json` 中的 `traex.installed` 与 `traex.ready` 字段即可，不要自己搜索文件系统或遍历主目录寻找配置文件**：

1. 若 `traex.ready == true`（本机已安装且 `traex login status` 已登录）：
   - 直接写入默认 `traex` 配置（免 API Key、零费用），无需额外测试或搜索：
     ```bash
     ~/.focus-now/bin/focus-ctl init-config --llm-provider traex --update-llm
     ```
2. 若 `traex.installed == true` 但 `traex.ready == false`（已装未登录），或 `traex.installed == false`，向用户提供简洁二选一：
   - **选项 A（免 Key 推荐）**：引导用户在终端执行 `traex login`（如未装先装 `traex`），登录完成后用 `~/.focus-now/bin/focus-ctl doctor --json` 确认 `traex.ready == true`，再执行 `--llm-provider traex --update-llm`；
   - **选项 B（自定义 OpenAI 兼容 API）**：请用户提供 `base_url`（如 `https://api.deepseek.com/v1` 或火山方舟接口）、`model` 和 `api_key`，执行：
     ```bash
     ~/.focus-now/bin/focus-ctl init-config \
       --llm-provider openai \
       --base-url "<BASE_URL>" \
       --model "<MODEL>" \
       --api-key "<API_KEY>" \
       --update-llm
     ```
     （切勿在回复中回显 `API_KEY`）。

### 第 5 步：写入通用默认画像、开机自启与首弹体验

1. 从 `lark-cli auth status` 自动读取本人姓名与 `feishu_open_id` 并同步进 `~/.focus-now/config/profile.yaml`（首次安装会自动生成通用中性模板，零问卷等待）：
   ```bash
   ~/.focus-now/bin/focus-ctl init-config --update-identity
   ```
2. 注册 3 个 macOS `LaunchAgent`（后端常驻 + 菜单栏客户端开机自启 + 每 12 小时静默自动更新）并拉起服务：
   ```bash
   ~/.focus-now/bin/focus-ctl start
   ```
3. 触发一条安全的本地欢迎测试胶囊，让用户亲眼看到桌面右上角非抢焦胶囊弹出：
   ```bash
   ~/.focus-now/bin/focus-ctl test-capsule
   ```
4. 复核 `~/.focus-now/bin/focus-ctl doctor` 返回 `READY`。

### 第 6 步：顺手注册本地常驻运维 Skill 并收尾

1. 将当前 `SKILL.md` 写入本机通用 Skill 目录（若 `~/.codex/skills` 或 `~/.claude/skills` 已存在也一并同步），方便用户日后随时唤起定制画像或排障：
   ```bash
   DIST_REPO="${FOCUS_NOW_DIST_REPO:-Richard-zeng/focus-now-release}"
   mkdir -p ~/.agents/skills/focus-now-setup
   curl -fsSL "https://raw.githubusercontent.com/${DIST_REPO}/main/skills/focus-now-setup/SKILL.md" \
     -o ~/.agents/skills/focus-now-setup/SKILL.md
   for extra_root in ~/.codex/skills ~/.claude/skills; do
     if [[ -d "$extra_root" ]]; then
       mkdir -p "$extra_root/focus-now-setup"
       cp ~/.agents/skills/focus-now-setup/SKILL.md "$extra_root/focus-now-setup/SKILL.md"
     fi
   done
   ```
2. 向用户简洁汇报结果：
   - 当前已运行版本、菜单栏护盾图标位置、已开启「每 12 小时静默自动更新（失败自动回滚）」；
   - 告知用户：**现在护盾已经生效！如果希望判定更懂你的具体工作，随时直接告诉我你的岗位、重点项目、特别关注人或不想被打扰的群，我帮你马上定制画像和规则。**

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
| 立即检查并更新到最新版 | `~/.focus-now/bin/focus-ctl update` |
| 回滚到上一稳定版本 | `~/.focus-now/bin/focus-ctl rollback` |
| 关闭 / 开启每 12 小时自动更新 | `~/.focus-now/bin/focus-ctl auto-update off` / `on` |
| 重启护盾前后端 | `~/.focus-now/bin/focus-ctl restart` |
| 弹出测试胶囊验证 UI | `~/.focus-now/bin/focus-ctl test-capsule` |
| 查看后端或更新器最近日志 | `tail -n 60 ~/.focus-now/data/backend.stderr.log` / `~/.focus-now/data/updater.log` |
| 卸载（保留个人配置） | `~/.focus-now/bin/focus-ctl uninstall` |
| 彻底卸载（含清空个人配置与日志） | `~/.focus-now/bin/focus-ctl uninstall --purge-config` |
