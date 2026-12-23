# Focus-Now — 极简个人注意力护盾（Attention Shield）

> **核心定位**：面向高频协作场景的桌面消息过滤小插件（以飞书为起点）。**只将真正值得打断当下的重要消息弹出到眼前，其余消息交还给飞书处理，默认仅记录静默统计。**

> **v0.1.19 更新**：新增独立离线运行环境与连续弹窗引导安装（免预装开发工具、可断点续跑），完善安装校验、模型实测与 12 小时自动更新可靠性；收紧群聊未点名裁判规则，减少未点名普通提问误弹。

- **绝不做“第二个飞书”**：零未读收件箱、零待办消息列表、零红点中心；
- **前后端彻底解耦**：Python / FastAPI 负责消息接入、上下文工程、规则/AI 判定与调度；macOS Swift / SwiftUI 客户端仅作为极简原生交互壳（菜单栏护盾小操作台 + 非抢焦悬浮胶囊）；
- **轻量与隐私优先**：配置与画像用本地 YAML 管理，会话滑动窗口、Thread 索引、实体缓存与决策冷却态全部采用**纯内存被动 TTL 淘汰**，零 SQLite 原始聊天记录落盘；
- **评测驱动（Eval-Driven）**：四层黄金测试集持续回归，死守 **`P0` 漏报 = 0** 红线；
- **12 小时静默自动更新**：后台定时静默检查正式 Release，避开正在查看的提醒胶囊原子切换版本，健康校验失败自动回滚，绝不覆盖你的个人配置。

---

## 系统架构

```mermaid
flowchart LR
    Feishu["飞书开放平台<br/>(lark-cli User 身份增量轮询)"] --> Ingest["1. 消息接入与清洗<br/>focus_now.ingestion"]
    Ingest --> Context["2. 上下文管理引擎<br/>focus_now.context"]
    Context --> Triage["3. 双阶段混合判定引擎<br/>focus_now.triage"]
    Triage -->|P0 / P1 通过门控| Dispatch["4. 防刷屏状态机与 Snooze<br/>focus_now.dispatch & server"]
    Triage -->|P2 / NOISE / 静默降级| Drop["静默放过<br/>(交还飞书)"]
    Dispatch <-->|WebSocket 127.0.0.1:8765/ws| MacApp["5. macOS 原生胶囊插件<br/>FocusNow.app"]
    Ingest -.->|双阶段脱敏采样| Eval["离线四层黄金测试集<br/>focus_now.eval"]
```

---

## 核心特性

1. **飞书 `user` 身份全量覆盖（只读轮询）**
   - 通过 `lark-cli` Device Flow OAuth 授权以本人 `user` 身份增量轮询，无需将机器人拉入工作群即可覆盖全量 1v1 单聊、普通群与话题群；
   - 原生支持 `--exclude-muted` 自动跳过已在飞书设为免打扰的会话，内置 `message_id` 幂等去重、撤回过滤、富文本（`post`）与交互告警卡片（`interactive`）语义清洗及精确 `position` Deep Link 跳转。
2. **高信噪比上下文管理引擎（Context Engineering）**
   - **纯内存事件时间 TTL 淘汰**：不落盘原始聊天记录；
   - **连发防抖微合并（Message Coalescing）**：同一人在短窗口内连发的碎片短句（如先发 `@我` 再发正文）合并为单条语义 Turn；
   - **双轨话题物理防串台**：沿 `root_id` / `parent_id` 精确抽取回复链，剔除群内同期穿插的无关讨论；
   - **零 LLM 外科手术式去噪（Microcompact）与 50/50 首尾截断**：严格控制单次判定 Token 预算，且将静态个人画像前缀与动态 `<system-reminder>` 分离以最大化命中云端 KV Context Cache。
3. **双阶段混合判定 + 策略门控 + 故障兜底**
   - **Stage 0 零成本前置过滤**：本人消息、纯礼貌附和词（`收到`/`好的`/`+1`）、机器人排队/思考中占位回执毫秒直弃；
   - **Stage 1 确定性规则快通道**：硬屏蔽（屏蔽机器人/群/关键词）与硬放行（VIP 联系人、紧急关键词、核心群 `@我`）毫秒直出；
   - **Stage 2 AI Judge 语义判定**：OpenAI 兼容接口（默认适配 `deepseek-flash`），先推理后分类结构化 JSON 输出，内置推理模型 `finish_reason == "length"` 自适应 `max_tokens` 倍增重试；
   - **Policy-as-Code 后置门控 & 选择性降级**：根据 `Normal` / `Deep Focus` / `Paused` 与动态任务（`force_allow` / `force_mute`）确定性裁决；LLM 超时或断网时自动执行选择性 Fail-Open（故障词保底 `P0`、真人 1v1/`@我` 保底 `P1`）与 Fail-Closed（泛群聊静默）。
4. **防连环刷屏与 macOS 非抢焦动态胶囊**
   - 基于 PagerDuty / Alertmanager 状态机与 `heapq` 最小堆调度器：同会话/同话题短时连发重要消息原地合并为 `+N 条进展`（`alert.update`），支持 `P1 -> P0` 自动提权、定时与“专注结束时” Snooze 重推、断线重连仅补发未过期活跃提醒；
   - 原生 Swift / SwiftUI 桌面插件（Style B 暗色毛玻璃胶囊）：`NSPanel`（`.nonactivatingPanel` + `canBecomeKey=false`）在全屏写代码或打字时弹出**不抢占键盘输入法焦点**，一键「跳转飞书 ↗」「原文展开」「我知道了」「稍后」「误报」。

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

macOS 13 及以上版本无需预装开发工具；只申请会话、消息、单聊与群聊的 4 项只读 IM 权限，不代发任何消息。授权被中断时执行 `~/.focus-now/bin/focus-ctl setup`。旧版若仍在访问原发布源，直接执行上面的安装命令，会保留已有个人配置并迁移更新源。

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

---

## 什么场景会弹出提醒？

| 专注模式 | 默认弹窗范围 | 动态当前任务（`current_task`）覆盖规则 |
| :--- | :--- | :--- |
| **`Normal`（常规模式）** | **`P0` + `P1`** 弹窗 | 命中临时屏蔽指令（`force_mute`）时，非 `P0` 降级静默 |
| **`Deep Focus`（深度专注）** | **仅 `P0`** 穿透弹窗 | 命中临时紧盯指令（`force_allow`）时，相关事项可特批穿透弹窗 |
| **`Paused`（暂停拦截）** | **全部静默** | 全部静默，不弹窗 |

> 真正的 `P0` 线上故障/紧急阻塞永远不会被动态任务 `force_mute` 静默。

如果同事直接 `@你` 求助，且直接引用的任务已阻塞数小时并影响核心业务或造成数据不全，第一阶段规则可以直接判为 `P0`，在深度专注时也能提醒。

**飞书可见时的展示规则**

上表决定后端发送哪些提醒。从消息发出到卡片显示前，只要飞书桌面端、飞书会议或图片预览在任意显示器顶层出现过，即使你已经切走，客户端也会静默确认这条提醒。无需打开具体会话。合并多条消息时按最新一条的发送时间判断。切出飞书后发来的新消息继续按原有规则处理。

首次显示前留出 250 毫秒检查应用切换。已有 `P0` 或 `P1` 卡片在切回飞书时直接隐藏。自动确认不触发整群 10 分钟静默。访问时间只保存在客户端内存中，重启后重新记录。手动运行 `focus-ctl test-capsule` 仍能查看欢迎卡。

---

## 历史评测基准（四层黄金测试集 × `deepseek-flash`）

> 2026-11-24 全量功能测试实测结果：

| 测试集层级 | 样本规模 | 纯规则基线 | 混合引擎（`deepseek-flash`） | `P0` 漏报（红线 = 0） |
| :--- | :---: | :---: | :---: | :---: |
| **Layer 1 基础黄金集（`golden_v1`）** | 96 条（40 合成 + 56 真实） | 59.4% | **96.9%（`93/96`）** · 客观红线 `51/51 (100%)` | **`0 / 20`** |
| **Layer 2 反事实对比集（`contrast_v1`）** | 36 条（18 组） | 72.2%（一致率 44.4%） | **83.3%（`30/36`）** · `context_flip 90%` | **`0 / 11`** |
| **Layer 3 连续消息流（`episodes_v1`）** | 8 段真实流（85 条消息） | 7/8（P0 漏 1） | **7/8 通过 · 窗口召回 100% · 重复弹窗 0** | **`0`** |
| **Layer 4 盲测留出集（`holdout_v1`）** | 20 条真实盲测 | — | **90.0%（`18/20`）** · 误报 `0 / 12` | **`0 / 3`** |

- **全栈自动化回归**：Python 后端单测 **`51/51`** PASS、macOS Swift 单测 **`6/6`** PASS、全链路 14 项端到端 E2E（含真实 LLM）**`14/14`** PASS、WebSocket 验收脚本 **`4/4`** PASS。

---

## 分发仓库结构

```text
focus-now-release/
├── README.md                         # 本文件
├── install.sh                        # macOS 13+ 终端一行安装引导脚本
├── bin/focus-ctl & focus_ctl.py      # 安装、体检、12 小时静默更新与回滚
├── docs/                             # 静态体验官网、AI 安装指南与发布元数据
├── skills/focus-now-setup/           # 跨 AI 编程助手全自动安装运维 Skill
└── templates/                        # 通用中性配置模板（画像 / 规则 / 模型 / 更新）
```

---

## WebSocket 协议与安全边界

- **服务端 → 客户端（`ServerEvent`）**：`status.sync`（权威状态快照）、`alert.popup`（新弹窗/重弹）、`alert.update`（防刷屏原地更新）。
- **客户端 → 服务端（`ClientEvent`）**：`focus.set`（切换专注模式与动态任务）、`alert.ack`（我知道了）、`alert.snooze`（定时/专注结束稍后提醒）、`alert.feedback`（误报反馈落盘 `backend/data/feedback_log.jsonl`）、`config.update`（规则编辑）、`profile.update`（关注画像编辑）。
- **隐私与安全**：
  - 飞书接口全程只读，绝不代发任何消息；
  - 后端与客户端调试桥均仅绑定 `127.0.0.1` 本地回环；
  - 个人 YAML 配置、API Key、本地采集草稿与映射表仅保存在本机 `~/.focus-now/config` 与 `data` 目录。

---

## 当前行为与验收范围

- 后端与飞书轮询状态可在菜单栏检查。「屏蔽规则与个人画像」支持维护屏蔽群、关键词和关注画像。安装版可以使用 LaunchAgent 自动启动。
- 当前 P0 保留至确认、过期或飞书前台自动收起。其他有效提醒按优先级在同一张卡片上依次展示。未完成的临时任务可以特批 P1，授权不能沿用到下一个任务。
- 默认只保留静默统计及提醒的脱敏快照。按天分片的审计日志默认保留 14 天。仅在需要完整本地调试时显式设置 `FOCUS_NOW_AUDIT_MODE=full` 并重启后端，清除此变量并重启后恢复默认。
- 误报会生成本机待复核草稿。旧记录可用 `focus-eval feedback --data-dir <数据目录>` 补录。未复核的草稿不会自动写入黄金集。
- V1 联合验收记录了本轮各模块的实际结果。连续一周真实流量稳定性尚未验收。
