---
name: focus-now-setup
description: Install, configure, troubleshoot, customize, update, or uninstall Focus-Now (macOS personal Feishu attention shield). Use whenever the user asks to install Focus-Now, fix Feishu/LLM configuration, customize profile or VIP rules, check status/logs, force an update or rollback, toggle 12-hour auto-updates, or uninstall Focus-Now.
---

# Focus-Now 安装与运维 Skill

支持 macOS 13 及以上。安装和升级需要访问官方发布源以获取运行包与独立运行环境，飞书授权与模型判定需要对应服务在线。只申请会话、消息、单聊与群聊的 4 项只读 IM 权限。禁止打印密钥、设备码和令牌，禁止递归扫描主目录。

## 工作流 A　首次安装或旧版迁移

在能访问网络和用户桌面的终端执行下方整条命令，申请必要的宿主权限。给命令留足 600 秒或使用可续等会话。在弹出授权页面后继续等待，不要求用户在聊天里回复确认。安装器管理依赖、配置、服务和体检，禁止自行安装全局依赖。重复执行保留个人画像、规则和已有模型。

```bash
(set -e; f=$(mktemp); trap 'rm -f "$f"' EXIT; curl -fsSL --retry 3 --connect-timeout 10 --max-time 60 https://richard-zeng.github.io/focus-now-release/install.sh -o "$f"; bash "$f")
```

### 处理未完成的安装

- 命令仍在运行时继续等待。同一时间只运行一个安装器。宿主终止进程后，如已生成新版管理器，用 `~/.focus-now/bin/focus-ctl setup --auth-timeout 300` 继续。否则重试上方命令。
- 无法弹窗或返回 `auth_required` 时，原样显示授权链接和二维码图片（`qr_path`），待授权后运行上述续跑命令。同一流程的有效飞书授权会继续，过期才重新发起。不要展示或记录设备码。
- 下载、校验、飞书或豆包安装失败时，说明失败步骤，核对网络连接后重试原命令。禁止要求用户提供模型密钥来解决下载失败。
- Intel Mac 无已登录的 traex 时，或收到 `needs_openai_config` 时，让用户在本机交互终端执行 `~/.focus-now/bin/focus-ctl setup --llm-provider openai`。密钥只在本地隐藏输入，禁止放到聊天或命令参数。
- `model_unavailable`、`not_ready` 或 `welcome_unconfirmed` 表示尚未完成，检查对应服务后续跑。`doctor` 会向配置的模型提交一条合成测试消息。收到非零退出码或缺少确认时，不宣称安装成功。

### 成功后

仅当退出码为 0、`status` 为 `ready` 且 `welcome_capsule_sent` 为 true 时，汇报实际版本、模型、自动更新开关及警告。提醒用户点击菜单栏护盾切换专注模式、设置特别关注人，点击欢迎胶囊的「知道了」即可收起。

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
