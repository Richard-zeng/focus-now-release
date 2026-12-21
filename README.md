# Focus-Now — 极简个人飞书注意力护盾（macOS）

**只把真正值得打断当下的飞书消息弹出到眼前，其余消息静默放过、不留痕，交还给飞书本身按你的节奏处理。**

- **零“第二个飞书”负担**：没有未读收件箱、待办列表和小红点中心，仅保留菜单栏护盾操作台与右上角非抢焦动态胶囊；
- **免 Xcode 秒级安装**：预编译通用架构（Apple Silicon + Intel）`FocusNow.app` 仅约 2 MB，后端由 `uv` 自动托管隔离 Python 环境；
- **12 小时静默自动更新**：后台定时静默检查正式 Release，避开正在查看的提醒胶囊原子切换版本，健康校验失败自动回滚，绝不覆盖你的个人配置。

---

## 1 分钟安装（直接粘贴给你的 AI 助手）

把下面这句口令复制到任意支持终端的 AI 工具中（**Trae / Claude Code / Codex / Antigravity / Cursor / OpenClaw**），AI 会全程帮你完成安装、飞书只读授权、模型接入和首弹验证：

```text
请读取 https://richard-zeng.github.io/focus-now-release/SKILL.md（备用源 https://raw.githubusercontent.com/Richard-zeng/focus-now-release/main/skills/focus-now-setup/SKILL.md）并连续执行完 Focus-Now 的安装、配置与启动。全程不要在中间步骤停下确认；如需飞书或豆包扫码/网页授权，请自动在桌面弹出授权页面或二维码并持续等待我完成授权，授权通过后自动继续直到体检 READY 并弹出欢迎胶囊。
```

> 装完即刻用通用默认画像生效并弹出一条欢迎测试胶囊；之后随时对 AI 说「帮我定制 Focus-Now 画像和关注人」即可进一步调优。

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
