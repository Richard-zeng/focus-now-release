# Focus-Now — 极简个人飞书注意力护盾（macOS）

**只把真正值得打断当下的飞书消息弹出到眼前，其余消息静默放过、不留痕，交还给飞书本身按你的节奏处理。**

- **零“第二个飞书”负担**：没有未读收件箱、待办列表和小红点中心，仅保留菜单栏护盾操作台与右上角非抢焦动态胶囊；
- **免 Xcode 安装**：预编译通用架构（Apple Silicon + Intel）`FocusNow.app` 仅约 2 MB，后端由 `uv` 自动托管隔离 Python 环境；
- **12 小时静默自动更新**：后台定时静默检查正式 Release，避开正在查看的提醒胶囊原子切换版本，健康校验失败自动回滚，绝不覆盖你的个人配置。

---

## 一键安装（直接粘贴给你的 AI 助手）

把下面这句口令复制到任意支持终端的 AI 工具中（**Trae / Claude Code / Codex / Antigravity / Cursor / OpenClaw**），AI 会全程帮你完成安装、飞书只读授权、模型接入和首弹验证：

```text
按 https://richard-zeng.github.io/focus-now-release/SKILL.md 一口气在本机装好并启动 Focus-Now，中途遇到授权弹窗后直接等我完成并继续。
```

终端安装和从旧版迁移使用同一条命令。

```bash
(set -e; f=$(mktemp); trap 'rm -f "$f"' EXIT; curl -fsSL --retry 3 --connect-timeout 10 --max-time 60 https://richard-zeng.github.io/focus-now-release/install.sh -o "$f"; bash "$f")
```

按弹窗完成飞书和模型授权。安装包与独立运行环境从官方发布源获取，模型和飞书仍需各自的在线服务。Apple Silicon 支持豆包工作，Intel 可复用已登录的 traex 或通过本机终端配置兼容 API。自检只提交合成消息。看到 READY 和欢迎胶囊后即可使用。

授权被中断时执行 `~/.focus-now/bin/focus-ctl setup`。旧版若仍在访问原发布源，直接执行上面的安装命令，会保留已有个人配置并迁移更新源。

---

## 本机目录布局

```text
~/.focus-now/
├── config/          # 你的个人画像、规则、模型与自动更新配置（升级/回滚绝不触碰）
├── data/            # 本地决策审计日志与更新器日志（纯本地，不上传）
├── bin/focus-ctl    # 确定性启停、体检、更新与回滚命令
├── releases/        # 缓存当前版与上一版（供一键/自动回滚）
└── current          # 原子指向当前激活版本
```

---

## 常用运维命令

```bash
# 查看当前版本、服务健康与自动更新状态
~/.focus-now/bin/focus-ctl status

# 环境与权限体检（飞书授权 / LLM / 前后端连通性）
~/.focus-now/bin/focus-ctl doctor

# 立即手动拉齐到最新版（默认每 12 小时已在后台自动静默更新）
~/.focus-now/bin/focus-ctl update

# 如遇异常，一键回滚到上一版本
~/.focus-now/bin/focus-ctl rollback

# 暂停 / 恢复 12 小时自动更新
~/.focus-now/bin/focus-ctl auto-update off
~/.focus-now/bin/focus-ctl auto-update on

# 卸载（默认保留 ~/.focus-now/config，加 --purge-config 彻底清空）
~/.focus-now/bin/focus-ctl uninstall
```
