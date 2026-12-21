---
name: focus-now-setup
description: Install, configure, troubleshoot, customize, update, or uninstall Focus-Now (macOS personal Feishu attention shield). Use whenever the user asks to install Focus-Now, fix Feishu/LLM configuration, customize profile or VIP rules, check status/logs, force an update or rollback, toggle 12-hour auto-updates, or uninstall Focus-Now.
---

# Focus-Now 安装与运维 Skill

你正在帮助用户在 **macOS（13+，支持 Apple Silicon 与 Intel）** 上安装、配置或维护 **Focus-Now 注意力护盾**。

## 核心铁律（必须严格遵守）

1. **一口气装完，绝不中途停顿**：拿到安装指令后直接执行到底，直到 `focus-ctl doctor` 为 `READY` 并弹出欢迎胶囊。**严禁**查完 macOS 版本/`uv` 后停下汇报，也**严禁**自己提前探测 GitHub Release 失败就放弃或向用户索要链接。
2. **沙箱工具直接申请宿主机网络与桌面权限**：若宿主工具默认在断网沙箱运行命令（如 Codex / Claude Code 等），请直接申请宿主机网络与本地桌面执行权限，不要把沙箱断网误判为源站不可用。
3. **授权弹窗后自动等待，超时即幂等续跑**：不要结束本轮让用户手动回复「已授权」。给安装命令留足 `300s–600s` 超时，安装器会自动在桌面弹出飞书授权浏览器页或豆包工作二维码并持续等待通过（60 秒过期会自动刷新）；若被宿主工具默认超时打断，**直接重跑** `~/.focus-now/bin/focus-ctl setup --auth-timeout 300` 断点续等（已完成步骤自动跳过）。
4. **只读安全与防 macOS 隐私弹窗**：对飞书全程只读、不打印任何密钥/Token、绝不覆盖 `~/.focus-now/config/`；**严禁**执行 `find ~`、`find /Users`、`ls -R ~`、`grep -r ~`、`mdfind` 等遍历 `$HOME` 的命令（会触发 `~/Music`、`~/Pictures`、`~/Documents` 等系统权限弹窗）。

---

## 工作流 A：首次安装（仅 1 条命令）

直接下载安装脚本到 `/tmp` 并执行（**不要用 `curl | bash` 管道，给足 `300s–600s` 超时**）：

```bash
curl -fsSL --retry 2 --connect-timeout 10 --max-time 30 \
  "https://richard-zeng.github.io/focus-now-release/install.sh" \
  -o /tmp/focus-now-install.sh \
|| curl -fsSL --retry 2 --connect-timeout 10 --max-time 30 \
  "https://raw.githubusercontent.com/Richard-zeng/focus-now-release/main/install.sh" \
  -o /tmp/focus-now-install.sh
bash /tmp/focus-now-install.sh
rm -f /tmp/focus-now-install.sh
```

该脚本全程幂等，自动完成：安装 `uv` → 多源回退下载并 SHA-256 校验 `focus-ctl`、后端 wheel 与通用架构 `FocusNow.app`（内置 `curl` 与国内 PyPI/Python 镜像兜底）→ 桌面弹出并等待飞书 4 个只读 IM Scope 授权 → 桌面弹出并等待豆包工作 CLI 扫码登录（Apple Silicon 免研发权限与 API Key）→ 同步身份与配置 → 注册 3 个 LaunchAgent 并启动 → 弹出欢迎胶囊 → 写入本地常驻运维 Skill → 输出 `focus-ctl doctor` 体检结果。

### 仅在脚本返回非 0 时按需处理

- **宿主工具默认超时中断**：直接重跑 `~/.focus-now/bin/focus-ctl setup --auth-timeout 300`，无需从头下载，继续等待剩余授权直至完成。
- **返回 `status: "auth_required"`（无桌面弹窗权限）或 `auth_timeout`**：原样展示输出中的授权链接在前、二维码图片（`qr_path`，无图能力时用 `lark-cli auth qrcode "<url>" --ascii`）在后，请用户授权后回复，随后重跑 `~/.focus-now/bin/focus-ctl setup --auth-timeout 300`。
- **返回 `status: "needs_openai_config"`（例如 Intel Mac 且无 `traex`）**：仅此时向用户索要 `base_url`、`model`、`api_key`（回复中严禁回显密钥），然后执行：
  ```bash
  ~/.focus-now/bin/focus-ctl setup \
    --llm-provider openai \
    --base-url "<BASE_URL>" \
    --model "<MODEL>" \
    --api-key "<API_KEY>"
  ```
- *说明*：不要主动探测或引导安装 `traex`；若用户明确指定 `traex` 且遇到 `403`，属于缺少研发网络权限，直接改走默认豆包工作 CLI，切勿引导联系 IT 服务台。

### 安装完成固定汇报（体检 `READY` 后完整保留）

仅替换 `<VERSION>`、`<FEISHU_SUMMARY>`、`<LLM_SUMMARY>` 为本次真实状态（如有 `warnings` 在末尾简短附注）：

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
2. 精准更新对应字段（`role`、`core_projects`、`kpis_and_focus`、`watched_topics`、`ignored_topics`、`extra_instructions`、`vip_senders`、`muted_bots`、`chat_rules`、`keyword_rules`）。
3. 提醒用户也可在顶部菜单栏面板直接增删「特别关注人」与切换专注模式。
4. 用 `~/.focus-now/bin/focus-ctl restart`（或 `~/.focus-now/bin/focus-ctl status`）确保配置无语法错误。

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
