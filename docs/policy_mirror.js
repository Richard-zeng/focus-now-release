/**
 * Browser-safe mirror of backend/src/focus_now/triage/policy.py.
 *
 * Keep this module dependency-free: it is loaded directly by GitHub Pages and
 * imported by Node during the release regression suite.
 */

export const FocusMode = Object.freeze({
  NORMAL: "normal",
  DEEP_FOCUS: "deep_focus",
  PAUSED: "paused",
});

export const PriorityLevel = Object.freeze({
  P0: "P0",
  P1: "P1",
  P2: "P2",
  NOISE: "NOISE",
});

export const DynamicTaskOverride = Object.freeze({
  NONE: "none",
  FORCE_ALLOW: "force_allow",
  FORCE_MUTE: "force_mute",
});

function normalizeMode(value) {
  return String(value ?? FocusMode.NORMAL).toLowerCase();
}

function normalizePriority(value) {
  return String(value ?? PriorityLevel.NOISE).toUpperCase();
}

function normalizeOverride(value) {
  return String(value ?? DynamicTaskOverride.NONE).toLowerCase();
}

export function applyPolicyGate({
  rawPriority,
  dynamicTaskOverride = DynamicTaskOverride.NONE,
  hasActiveDynamicTask = false,
  focusMode = FocusMode.NORMAL,
  activeCooldownHit = false,
  enforceCooldown = false,
} = {}) {
  const mode = normalizeMode(focusMode);
  const rawOverride = normalizeOverride(dynamicTaskOverride);
  const effectiveOverride = hasActiveDynamicTask
    ? rawOverride
    : DynamicTaskOverride.NONE;
  let priority = normalizePriority(rawPriority);

  // 1. Global shield pause.
  if (mode === FocusMode.PAUSED) {
    return {
      priority: PriorityLevel.NOISE,
      shouldPopup: false,
      effectiveOverride: DynamicTaskOverride.NONE,
      cooldownSuppressed: false,
      policyNote: "FocusMode=paused 全局静音",
    };
  }

  // 2. Active DynamicTask suppression. Genuine P0 outages always penetrate.
  if (
    effectiveOverride === DynamicTaskOverride.FORCE_MUTE &&
    priority !== PriorityLevel.P0
  ) {
    if (priority === PriorityLevel.P1) priority = PriorityLevel.P2;
    return {
      priority,
      shouldPopup: false,
      effectiveOverride,
      cooldownSuppressed: false,
      policyNote: "命中当前动态任务临时屏蔽指令 (force_mute)",
    };
  }

  // 3. DynamicTask exemption and focus-mode threshold.
  let shouldPopup;
  let policyNote;
  if (effectiveOverride === DynamicTaskOverride.FORCE_ALLOW) {
    if (priority === PriorityLevel.P2 || priority === PriorityLevel.NOISE) {
      priority = PriorityLevel.P1;
    }
    shouldPopup = true;
    policyNote = "命中当前动态任务特批放行指令 (force_allow)";
  } else if (mode === FocusMode.DEEP_FOCUS) {
    shouldPopup = priority === PriorityLevel.P0;
    policyNote = shouldPopup ? "" : "Deep Focus 模式下非 P0 事项静默降级";
  } else {
    shouldPopup = priority === PriorityLevel.P0 || priority === PriorityLevel.P1;
    policyNote = "";
  }

  // 4. Sequential anti-burst cooldown suppression.
  if (enforceCooldown && shouldPopup && activeCooldownHit) {
    return {
      priority,
      shouldPopup: false,
      effectiveOverride,
      cooldownSuppressed: true,
      policyNote: "命中同会话/同话题 15m 弹窗冷却窗口，抑制重复新弹窗",
    };
  }

  return {
    priority,
    shouldPopup,
    effectiveOverride,
    cooldownSuppressed: false,
    policyNote,
  };
}

