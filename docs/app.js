import {
  applyPolicyGate,
  FocusMode,
} from "./policy_mirror.js";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

const fallbackMeta = {
  version: "0.1.15",
  published_at: "2026-12-21T12:00:00Z",
  dist_repo: "Richard-zeng/focus-now-release",
  pages_url: "https://richard-zeng.github.io/focus-now-release/",
  release_url: "https://github.com/Richard-zeng/focus-now-release/releases/tag/v0.1.15",
  assets: {},
};

function resolvePortalBase(pagesUrl) {
  const { protocol, hostname, href } = window.location;
  const isRemoteHttp =
    (protocol === "https:" || protocol === "http:") &&
    hostname &&
    hostname !== "localhost" &&
    hostname !== "127.0.0.1";
  if (!isRemoteHttp) {
    return pagesUrl;
  }
  return new URL("./", href).href.replace(/\/?$/, "/");
}

async function loadReleaseMeta() {
  let meta = fallbackMeta;
  try {
    const response = await fetch("./release-meta.json", { cache: "no-store" });
    if (!response.ok) throw new Error(`release-meta ${response.status}`);
    meta = { ...fallbackMeta, ...(await response.json()) };
  } catch (error) {
    console.info("Focus-Now release metadata fallback active", error);
  }

  const version = String(meta.version || fallbackMeta.version).replace(/^v/, "");
  const repoUrl = `https://github.com/${meta.dist_repo}`;
  const pagesUrl = String(meta.pages_url || fallbackMeta.pages_url).replace(/\/?$/, "/");
  const portalBase = resolvePortalBase(pagesUrl);
  const mirrorNoSlash = portalBase.replace(/\/+$/, "");
  const isCustomMirror = portalBase !== pagesUrl;
  const releaseUrl = meta.release_url || `${repoUrl}/releases/tag/v${version}`;
  const universal = meta.assets?.macos_app?.universal ||
    Object.values(meta.assets?.macos_app || {})[0];
  const checksums = meta.assets?.checksums;
  const universalHref = universal?.filename
    ? `${portalBase}releases/latest/${universal.filename}`
    : (universal?.url || releaseUrl);
  const checksumsHref = checksums?.filename
    ? `${portalBase}releases/latest/${checksums.filename}`
    : (checksums?.url || releaseUrl);

  $$("[data-release-version]").forEach((node) => { node.textContent = version; });
  $$("[data-repo-link]").forEach((node) => { node.href = repoUrl; });
  $$("[data-release-link]").forEach((node) => { node.href = `${repoUrl}/releases`; });
  $$("[data-footer-release]").forEach((node) => { node.textContent = `v${version} · Universal Release`; });
  $$("[data-release-date]").forEach((node) => {
    node.textContent = String(meta.published_at || "").slice(0, 10) || "最新发布";
  });
  $$("[data-universal-link]").forEach((node) => { node.href = universalHref; });
  $$("[data-checksums-link]").forEach((node) => { node.href = checksumsHref; });

  const terminalCommand = isCustomMirror
    ? `curl -fsSL ${portalBase}install.sh | FOCUS_NOW_MIRROR_BASE=${mirrorNoSlash} bash`
    : `curl -fsSL ${pagesUrl}install.sh | bash`;
  const rawSkillUrl = `https://raw.githubusercontent.com/${meta.dist_repo}/main/skills/focus-now-setup/SKILL.md`;
  const aiCommand = isCustomMirror
    ? `请读取 ${portalBase}SKILL.md（备用源 ${pagesUrl}SKILL.md）并连续执行完 Focus-Now 的安装、配置与启动（下载源优先设置 FOCUS_NOW_MIRROR_BASE=${mirrorNoSlash}）。全程不要在中间步骤停下确认；如需飞书或豆包扫码/网页授权，请自动在桌面弹出授权页面或二维码并持续等待我完成授权，授权通过后自动继续直到体检 READY 并弹出欢迎胶囊。`
    : `请读取 ${pagesUrl}SKILL.md（备用源 ${rawSkillUrl}）并连续执行完 Focus-Now 的安装、配置与启动。全程不要在中间步骤停下确认；如需飞书或豆包扫码/网页授权，请自动在桌面弹出授权页面或二维码并持续等待我完成授权，授权通过后自动继续直到体检 READY 并弹出欢迎胶囊。`;
  $$("[data-terminal-command]").forEach((node) => { node.textContent = terminalCommand; });
  $$("[data-ai-command]").forEach((node) => { node.textContent = aiCommand; });
  $$("[data-pages-install-url]").forEach((node) => { node.textContent = `${portalBase}install.sh`; });
}

function setupHeader() {
  const header = $("[data-header]");
  if (!header) return;
  const sync = () => header.classList.toggle("is-scrolled", window.scrollY > 8);
  sync();
  window.addEventListener("scroll", sync, { passive: true });
}

function setupQuickInstallPopover() {
  const trigger = $("[data-quick-toggle]");
  const popover = $("[data-quick-popover]");
  if (!trigger || !popover) return;

  const setOpen = (open) => {
    popover.hidden = !open;
    trigger.setAttribute("aria-expanded", String(open));
  };

  trigger.addEventListener("click", (event) => {
    event.stopPropagation();
    setOpen(popover.hidden);
  });

  document.addEventListener("click", (event) => {
    if (!popover.hidden && !popover.contains(event.target) && !trigger.contains(event.target)) {
      setOpen(false);
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !popover.hidden) {
      setOpen(false);
    }
  });
}

let autoPlayedBurst = false;
let triggerBurstDemo = null;

function setupStage() {
  const stage = $("[data-product-stage]");
  const tabs = $$("[data-stage-tab]");
  const panels = $$("[data-stage-panel]");
  const progress = $("[data-stage-progress]");
  if (!stage || !tabs.length || !progress) return;

  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  let active = 0;
  let timer = null;
  let manualPaused = false;
  let hovering = false;

  const stop = () => {
    if (timer) window.clearTimeout(timer);
    timer = null;
    progress.classList.remove("is-running");
  };
  const schedule = () => {
    stop();
    if (manualPaused || hovering || reducedMotion) return;
    void progress.offsetWidth;
    progress.classList.add("is-running");
    timer = window.setTimeout(() => show((active + 1) % tabs.length), 7000);
  };
  const show = (index) => {
    active = index;
    tabs.forEach((tab, i) => {
      const selected = i === index;
      tab.classList.toggle("is-active", selected);
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
    });
    panels.forEach((panel, i) => {
      const selected = i === index;
      panel.hidden = !selected;
      panel.classList.toggle("is-active", selected);
    });
    if (index === 3 && !autoPlayedBurst && !reducedMotion && typeof triggerBurstDemo === "function") {
      autoPlayedBurst = true;
      void triggerBurstDemo();
    }
    schedule();
  };

  tabs.forEach((tab, index) => tab.addEventListener("click", () => {
    manualPaused = true;
    show(index);
  }));
  stage.addEventListener("pointerenter", () => { hovering = true; stop(); });
  stage.addEventListener("pointerleave", () => { hovering = false; schedule(); });
  show(0);
}

function setupCapsule() {
  const capsule = $("[data-capsule]");
  const drawer = $("[data-capsule-drawer]");
  const expand = $("[data-capsule-expand]");
  const toast = $("[data-capsule-toast]");
  if (!capsule || !drawer || !expand || !toast) return;

  expand.addEventListener("click", () => {
    drawer.hidden = !drawer.hidden;
    expand.textContent = drawer.hidden ? "原文" : "收起";
  });
  $("[data-capsule-jump]")?.addEventListener("click", () => {
    toast.textContent = "已定位到飞书对应消息位置，跳转后胶囊自动收起。";
  });
  $("[data-capsule-ack]")?.addEventListener("click", () => {
    capsule.classList.toggle("is-dismissed");
    toast.textContent = capsule.classList.contains("is-dismissed")
      ? "已确认收起 · 该群未来 10 分钟保持安静（突发新 P0 照常穿透）。"
      : "提醒卡片已恢复显示。";
  });
  $("[data-capsule-snooze]")?.addEventListener("click", () => {
    toast.textContent = "已延后提醒：15 分钟后若仍未处理将再次浮现。";
  });
  $("[data-capsule-feedback]")?.addEventListener("click", () => {
    toast.textContent = "已记为误报并自动脱敏存为本地样本，不会触发整群静默。";
  });
}

const policyMessages = [
  {
    title: "支付回调连续报 500，线上退款堆积",
    priority: "P0",
    override: "none",
    detail: "线上核心故障，任何专注模式下都立即弹窗",
  },
  {
    title: "直属主管私聊：请确认周四方案定稿",
    priority: "P1",
    override: "none",
    detail: "常规模式立即提醒，深度专注期间暂缓打扰",
  },
  {
    title: "发布群：首轮 10% 灰度流量监控平稳",
    priority: "P2",
    override: "force_allow",
    detail: "命中你正在盯的临时任务，特批放行弹窗",
    idleDetail: "未设置临时任务时，普通进展静默留在飞书",
  },
  {
    title: "部门群：下周例行周报模板已更新",
    priority: "P1",
    override: "force_mute",
    detail: "与当前正在盯的临时任务无关，自动暂时静默",
    idleDetail: "未设置临时任务时，按常规协作事项提醒",
  },
  {
    title: "茶水间群：三点半奶茶拼单还差一位",
    priority: "NOISE",
    override: "none",
    detail: "日常闲聊拼单，静默留在飞书不弹窗",
  },
];

function setupPolicyConsole() {
  const list = $("[data-policy-list]");
  const task = $("[data-dynamic-task]");
  const expiry = $("[data-task-expiry]");
  const durationButtons = $$("[data-task-duration]");
  const clearTask = $("[data-task-clear]");
  const modeButtons = $$("[data-mode]");
  if (!list || !task || !expiry || !clearTask) return;
  let mode = FocusMode.NORMAL;

  const describeNote = (message, result, hasTask) => {
    if (mode === FocusMode.PAUSED) {
      return "护盾已暂停，所有提醒暂时静默交还飞书";
    }
    if (hasTask && message.override === "force_allow" && result.shouldPopup) {
      return "命中当前临时任务，特批穿透深度专注";
    }
    if (hasTask && message.override === "force_mute" && !result.shouldPopup) {
      return "与当前临时任务无关，自动压制不弹窗";
    }
    if (!hasTask && message.idleDetail) {
      return message.idleDetail;
    }
    return message.detail;
  };

  const expiryLabel = (minutes) => {
    const expiresAt = new Date(Date.now() + minutes * 60 * 1000);
    const hours = String(expiresAt.getHours()).padStart(2, "0");
    const mins = String(expiresAt.getMinutes()).padStart(2, "0");
    return `${hours}:${mins} 过期`;
  };

  const render = () => {
    const hasTask = task.value.trim().length > 0;
    durationButtons.forEach((button) => { button.disabled = !hasTask; });
    clearTask.disabled = !hasTask;
    list.replaceChildren(...policyMessages.map((message) => {
      const result = applyPolicyGate({
        rawPriority: message.priority,
        dynamicTaskOverride: message.override,
        hasActiveDynamicTask: hasTask,
        focusMode: mode,
        activeCooldownHit: false,
        enforceCooldown: false,
      });
      const row = document.createElement("div");
      row.className = result.shouldPopup ? "message-decision is-popup" : "message-decision";
      const title = document.createElement("strong");
      title.textContent = message.title;
      const detail = document.createElement("small");
      detail.textContent = describeNote(message, result, hasTask);
      const badge = document.createElement("b");
      badge.textContent = result.shouldPopup ? `${result.priority} · 弹窗` : "静默";
      badge.className = result.shouldPopup ? "pass" : "";
      row.append(title, detail, badge);
      return row;
    }));
  };

  modeButtons.forEach((button) => button.addEventListener("click", () => {
    mode = button.dataset.mode;
    modeButtons.forEach((item) => item.classList.toggle("is-active", item === button));
    render();
  }));
  durationButtons.forEach((button) => button.addEventListener("click", () => {
    if (!task.value.trim()) return;
    expiry.textContent = expiryLabel(Number(button.dataset.taskDuration));
    render();
  }));
  clearTask.addEventListener("click", () => {
    task.value = "";
    expiry.textContent = "未设置";
    render();
    task.focus();
  });
  task.addEventListener("input", () => {
    if (!task.value.trim()) expiry.textContent = "未设置";
    render();
  });
  expiry.textContent = expiryLabel(120);
  render();

  const vipInput = $("[data-vip-input]");
  const vipList = $("[data-vip-list]");
  const vipCount = $("[data-vip-count]");
  const syncVipCount = () => {
    if (vipCount && vipList) vipCount.textContent = `已关注 ${vipList.children.length} 位`;
  };
  const addVip = () => {
    const value = vipInput?.value.trim();
    if (!value || !vipList) return;
    const chip = document.createElement("button");
    chip.type = "button";
    chip.textContent = `${value} ×`;
    chip.addEventListener("click", () => { chip.remove(); syncVipCount(); });
    vipList.append(chip);
    vipInput.value = "";
    syncVipCount();
  };
  $$("button", vipList).forEach((chip) => chip.addEventListener("click", () => { chip.remove(); syncVipCount(); }));
  $("[data-vip-add]")?.addEventListener("click", addVip);
  vipInput?.addEventListener("keydown", (event) => { if (event.key === "Enter") addVip(); });
}

const contrastPairs = [
  [
    "三点半下午茶拼单还差一位，菜单发群里啦，大家看看喝哪家。",
    "支付回调连续报 500，线上订单和商户退款已经开始堆积了！",
  ],
  [
    "周五团建烤肉店投票链接发出来了，大家下班前顺手投一票。",
    "大额结算审批单已经卡了整整 4 小时，核心商户今天没法出账。",
  ],
  [
    "下个月的值班排班表更新在共享文档了，有空核对下自己的日期。",
    "主库变更卡在回滚阶段，核心读写请求开始大面积报超时异常！",
  ],
];

function setupContrasts() {
  const controls = $$("[data-contrast]");
  const left = $("[data-contrast-left-context]");
  const right = $("[data-contrast-right-context]");
  controls.forEach((control) => control.addEventListener("click", () => {
    const index = Number(control.dataset.contrast);
    controls.forEach((item) => item.classList.toggle("is-active", item === control));
    if (left) left.textContent = contrastPairs[index][0];
    if (right) right.textContent = contrastPairs[index][1];
  }));
}

function setupBurstDemo() {
  const button = $("[data-burst-run]");
  const card = $("[data-burst-card]");
  const count = $("[data-burst-count]");
  const priority = $("[data-burst-priority]");
  const summary = $("[data-burst-summary]");
  const status = $("[data-burst-status]");
  const dot = $("[data-burst-dot]");
  if (!button || !card || !count || !priority || !summary || !status || !dot) return;
  let running = false;

  const run = async () => {
    if (running) return;
    running = true;
    button.disabled = true;
    card.classList.remove("is-p0");
    dot.className = "status-dot status-p1";
    priority.textContent = "P1 · 交易核心保障群";
    count.textContent = "+0 条进展";
    summary.textContent = "支付回调错误率异常，需要关注灰度监控状态。";
    status.textContent = "14:07 首条消息到达 · 建立单张提醒胶囊";

    await new Promise((resolve) => window.setTimeout(resolve, 650));
    count.textContent = "+1 条进展";
    summary.textContent = "回调错误率升至 37%，自动切流已暂停。";
    card.classList.remove("is-pulsing");
    void card.offsetWidth;
    card.classList.add("is-pulsing");
    status.textContent = "14:09 第二条跟进到达 · 在同一张卡片原地刷新摘要";

    await new Promise((resolve) => window.setTimeout(resolve, 650));
    count.textContent = "+2 条进展";
    priority.textContent = "P0 · 交易核心保障群";
    dot.className = "status-dot status-p0";
    summary.textContent = "线上订单结算已受影响，回滚审批单等你立即确认。";
    card.classList.remove("is-pulsing");
    void card.offsetWidth;
    card.classList.add("is-pulsing", "is-p0");
    status.textContent = "14:11 事态升级并 @你 · 原地升为 P0，全程只弹一张卡。";

    button.textContent = "重新演示 3 条消息合并";
    button.disabled = false;
    running = false;
  };

  triggerBurstDemo = run;
  button.addEventListener("click", () => { void run(); });
}

function setupDisplayDemo() {
  const toggle = $("[data-display-toggle]");
  const feishu = $("[data-feishu-window]");
  const capsule = $("[data-monitor-capsule]");
  const label = $("[data-secondary-label]");
  const copy = $("[data-display-copy]");
  if (!toggle || !feishu || !capsule || !label || !copy) return;
  let visible = false;
  toggle.addEventListener("click", () => {
    visible = !visible;
    feishu.hidden = !visible;
    capsule.classList.toggle("is-hidden", visible);
    label.textContent = visible ? "副显示器 · 飞书桌面端" : "副显示器 · 技术资料页";
    toggle.textContent = visible ? "把副屏飞书切回后台" : "在副屏切出飞书窗口";
    copy.textContent = visible
      ? "检测到副屏已经看着飞书，主屏右上角的胶囊自动收起，不重复遮挡视线。"
      : "两块屏幕都没看飞书时，重要提醒会在主屏右上角轻声浮现。";
  });
}

const sourceStories = {
  p2p: {
    scene: "场景：合作同事私聊确认发布细节",
    sender: "林远 · 私聊消息",
    msg: "“下午两点切 10% 灰度流量，回滚阈值按刚定的千分之三走，你这边确认没问题吧？”",
    reason: "识别为合作同事发来的明确工作确认，不是“好的 / 收到”之类的礼貌寒暄；结合你的职责画像判定为需要及时回复的协作事项。",
    tier: "p1",
    badge: "弹出 P1 轻量胶囊",
    desc: "右上角浮现一句话摘要，不抢走正在打字的键盘光标；若你正处于深度专注模式，则自动暂缓打扰。",
  },
  alerts: {
    scene: "场景：核心业务群突发线上故障求助",
    sender: "交易核心保障群 · 赵航",
    msg: "“线上支付回调连续报 500，商户退款队列已经积压超 2000 笔，急需值班负责人介入！”",
    reason: "直接命中核心链路生产故障信号，无需排队等待普通消息分析，第一时间走高优快通道触发最高级别提醒。",
    tier: "p0",
    badge: "立即弹出 P0 紧急胶囊",
    desc: "穿透常规与深度专注模式，在屏幕右上角醒目浮现，点击即可一键跳转到飞书对应故障消息。",
  },
  thread: {
    scene: "场景：热闹大群的话题回复链里有人向你求助",
    sender: "研发大群（主群正聊咖啡拼单） · 话题回复",
    msg: "“回复【灰度核对帖】：@你 刚跑完双写比对，发现有 3 笔冲正账单差额没对齐，能帮忙看一眼吗？”",
    reason: "自动剥离主群同一分钟刷屏的十几条咖啡拼单闲聊，只顺着这条话题的回复链还原前文，精准识别出对账异常。",
    tier: "p1",
    badge: "弹出 P1 轻量胶囊",
    desc: "浓缩话题前因后果给出一句话摘要，点“跳转飞书”直接定位到该条话题回复。",
  },
  card: {
    scene: "场景：监控机器人推送实时异常报警卡片",
    sender: "线上监控助手 · 报警卡片",
    msg: "“【严重告警】结算核心网关成功率跌至 62.4%，持续 3 分钟未恢复，影响核心出账链路。”",
    reason: "自动过滤卡片冗长的装饰边框与模板套话，提取故障核心指标，严格区分“实时线上报警”与“例行统计报表”。",
    tier: "p0",
    badge: "立即弹出 P0 紧急胶囊",
    desc: "提炼关键受损指标直接弹窗；同源后续报警自动归并到同一张卡片更新，避免满屏轰炸。",
  },
  approval: {
    scene: "场景：引用历史卡单记录催办关键阻塞",
    sender: "资金清结算群 · 孙悦（引用 4 小时前消息）",
    msg: "“@你 早上提的这张大额退款审批单还卡在复核节点，商户财务已经在群里催第三次了。”",
    reason: "单看字面没有“宕机 / 报错”等关键词，但顺着被引用原帖识别出核心业务已阻塞数小时且明确找你处理，升级为最高优。",
    tier: "p0",
    badge: "立即弹出 P0 紧急胶囊",
    desc: "穿透深度专注模式立即提醒，防止没有故障关键词的严重业务阻塞被误伤漏掉。",
  },
  mention: {
    scene: "场景：项目群里同事正常 @你 询问排期",
    sender: "双周迭代协作群 · 周琳",
    msg: "“@你 下周三的联调评审改到下午四点可以吗？如果没冲突我就发日历邀请啦。”",
    reason: "识别为针对你本人的常规工作协同，需要知晓但不属于争分夺秒的线上火情，归为普通重要协作。",
    tier: "p1",
    badge: "常规模式弹窗 · 深度专注暂缓",
    desc: "平时轻声浮现提醒；当你开启深度专注攻坚写代码时自动安静收好，把整块时间留给你。",
  },
  bot: {
    scene: "场景：群内定时推送每日统计晨报卡片",
    sender: "效能统计助手 · 定时播报",
    msg: "“【每日研发效能晨报】昨日全组共合并 24 个分支，流水线平均耗时 6 分 12 秒，点击查看周环比。”",
    reason: "识别为每日固定时间群发的例行汇总播报，无需任何人在当下停下手头工作立刻响应。",
    tier: "silent",
    badge: "桌面保持安静 · 留在飞书",
    desc: "不弹窗、不响铃，今日静默过滤计数 +1，等你休息时回飞书正常浏览即可。",
  },
  forward: {
    scene: "场景：百人大群转发历史聊天记录同步背景",
    sender: "跨部门项目大群 · 吴迪",
    msg: "“[合并转发的聊天记录：客户访谈原始纪要（共 18 条）] 同步一下上周调研背景供大家参考。”",
    reason: "等待附言合并后确认该转发并未 @你，也没有要求你跟进动作，属于纯背景资料同步。",
    tier: "silent",
    badge: "桌面保持安静 · 留在飞书",
    desc: "为你挡掉大群资料同步带来的无谓视线打断，保持桌面零干扰。",
  },
  chat: {
    scene: "场景：群聊接龙、表情包附和与下午茶拼单",
    sender: "部门日常群 · 多人连发",
    msg: "“收到 +1”“哈哈哈哈太真实了”“奶茶车三点发车，要喝杨枝甘露的抓紧接龙～”",
    reason: "在本地毫秒级识别出纯附和词与生活闲聊，甚至不需要消耗大模型算力即可直接静默放过。",
    tier: "silent",
    badge: "桌面保持安静 · 留在飞书",
    desc: "零延迟静默归还飞书，让日常群聊回归轻松，不占用你宝贵的专注心力。",
  },
};

function setupSources() {
  const nodes = $$("[data-source]");
  const paths = $$("[data-flow-index]");
  const scene = $("[data-story-scene]");
  const sender = $("[data-story-sender]");
  const msg = $("[data-story-msg]");
  const reason = $("[data-story-reason]");
  const box = $("[data-story-result-box]");
  const dot = $("[data-story-dot]");
  const badge = $("[data-story-badge]");
  const desc = $("[data-story-desc]");

  nodes.forEach((node) => node.addEventListener("click", () => {
    const story = sourceStories[node.dataset.source];
    if (!story) return;
    const idx = node.dataset.sourceIndex;
    nodes.forEach((item) => item.classList.toggle("is-active", item === node));
    paths.forEach((path) => path.classList.toggle("is-active", path.dataset.flowIndex === idx));

    if (scene) scene.textContent = story.scene;
    if (sender) sender.textContent = story.sender;
    if (msg) msg.textContent = story.msg;
    if (reason) reason.textContent = story.reason;
    if (badge) badge.textContent = story.badge;
    if (desc) desc.textContent = story.desc;
    if (box) {
      box.className = "story-desktop-result";
      if (story.tier === "p0") box.classList.add("is-popup");
      if (story.tier === "p1") box.classList.add("is-popup-p1");
    }
    if (dot) {
      dot.className = "status-dot";
      if (story.tier === "p0") dot.classList.add("status-p0");
      if (story.tier === "p1") dot.classList.add("status-p1");
    }
  }));
}

const inspectData = {
  thread: {
    title: "群里再热闹，也不会串台误判",
    copy: "很多大群经常一边有人聊下午茶，一边有人在回复某条故障帖。Focus-Now 不会把群里最近十几条消息胡乱拼在一起，而是顺着回复链单独提取同一话题的前因后果，并把穿插其间的无关闲聊干净剥离。",
    metrics: [["独立回复链", "还原真实前文"], ["46 处串台", "实测精准阻断"], ["~234 tokens", "单次轻量上下文"]],
  },
  task: {
    title: "一句话交代今天正在盯什么",
    copy: "深度专注不代表两耳不闻窗外事。你可以在菜单栏随手写一句“盯下午灰度发布”并设定 1 小时或 2 小时有效期：相关群聊进展会自动获得临时通行证，无关讨论暂时静默，到点自动恢复常态；而真正的 P0 事故永远拥有最高豁免权。",
    metrics: [["1h / 2h", "到期自动恢复"], ["P0 永不漏报", "最高安全豁免"], ["288 种组合", "策略门控零偏差"]],
  },
  cooldown: {
    title: "点过“知道了”，同群自动安静 10 分钟",
    copy: "当你手动点击胶囊上的“知道了”或“跳转飞书”，说明你已经接手了这个群的讨论，接下来 10 分钟内该群的普通跟进不再反复弹窗追着你；如果是因为屏幕正开着飞书而自动收起，则只做短暂去重，绝不误吞后续新提醒。",
    metrics: [["10 分钟", "接手后整群安静"], ["智能区分", "手动确认与屏幕可见"], ["0 漏报", "新发 P0 照常穿透"]],
  },
  feedback: {
    title: "觉得不该弹？点一下越用越准",
    copy: "遇到不想被打断的提醒，点一下胶囊右下角的小旗子即可标记误报。系统不会鲁莽篡改线上规则，而是在本地自动抹除姓名、群名、单号等敏感信息，生成一条干净的待复核评测样本，让过滤边界越磨越贴合你的习惯。",
    metrics: [["双阶段脱敏", "自动抹除隐私信息"], ["4 层评测集", "锁死回归质量"], ["0 / 120", "严格守住 P0 零漏报"]],
  },
  update: {
    title: "无感静默升级，异常自动回退",
    copy: "每 12 小时在后台安静检查新版本，校验完整 SHA256 签名后在独立目录完成预装，并特意等到桌面没有活跃提醒胶囊时才秒级切换。如果切换后 15 秒内前后端任一健康检查未通过，立即自动回退到上一稳定版本。",
    metrics: [["12 小时", "后台无感巡检"], ["SHA256", "安装包完整校验"], ["15 秒自愈", "异常自动回退旧版"]],
  },
  ctl: {
    title: "装卸干脆利落，一行命令体检",
    copy: "所有安装、启停、开机自启托管、全链路体检、版本回退与彻底卸载，全部收敛在一个零外部依赖的 focus-ctl 命令中。你的个人配置始终独立保存在 ~/.focus-now/config，重装或升级绝不丢失，不想用时一行命令清得干干净净。",
    metrics: [["focus-ctl", "统一生命周期管理"], ["配置独立隔离", "升级重装零丢失"], ["一键卸载", "不留后台黑盒残留"]],
  },
};

function setupInspectModal() {
  const modal = $("[data-inspect-modal]");
  if (!modal) return;
  $$("[data-inspect]").forEach((card) => card.addEventListener("click", () => {
    const data = inspectData[card.dataset.inspect];
    if (!data) return;
    $("[data-modal-title]").textContent = data.title;
    $("[data-modal-copy]").textContent = data.copy;
    const metrics = $("[data-modal-metrics]");
    metrics.replaceChildren(...data.metrics.map(([value, label]) => {
      const item = document.createElement("div");
      const strong = document.createElement("strong");
      const span = document.createElement("span");
      strong.textContent = value;
      span.textContent = label;
      item.append(strong, span);
      return item;
    }));
    modal.showModal();
  }));
  $("[data-modal-close]")?.addEventListener("click", () => modal.close());
  modal.addEventListener("click", (event) => {
    const box = modal.getBoundingClientRect();
    if (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom) {
      modal.close();
    }
  });
}

function setupInstallTabs() {
  const tabs = $$("[data-install-tab]");
  const panels = $$("[data-install-panel]");
  tabs.forEach((tab) => tab.addEventListener("click", () => {
    tabs.forEach((item) => {
      const selected = item === tab;
      item.classList.toggle("is-active", selected);
      item.setAttribute("aria-selected", String(selected));
    });
    panels.forEach((panel) => { panel.hidden = panel.dataset.installPanel !== tab.dataset.installTab; });
  }));
}

async function copyText(text) {
  if (navigator.clipboard?.writeText && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.append(area);
  area.select();
  const copied = document.execCommand("copy");
  area.remove();
  if (!copied) throw new Error("copy command failed");
}

function setupCopyButtons() {
  $$("[data-copy-target]").forEach((button) => button.addEventListener("click", async () => {
    const target = $(button.dataset.copyTarget);
    if (!target) return;
    const original = button.textContent;
    try {
      await copyText(target.textContent.trim());
      button.textContent = "已复制";
    } catch {
      button.textContent = "请手动复制";
      const selection = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(target);
      selection?.removeAllRanges();
      selection?.addRange(range);
    }
    window.setTimeout(() => { button.textContent = original; }, 1800);
  }));
}

setupHeader();
setupQuickInstallPopover();
setupBurstDemo();
setupStage();
setupCapsule();
setupPolicyConsole();
setupContrasts();
setupDisplayDemo();
setupSources();
setupInspectModal();
setupInstallTabs();
setupCopyButtons();
void loadReleaseMeta();
