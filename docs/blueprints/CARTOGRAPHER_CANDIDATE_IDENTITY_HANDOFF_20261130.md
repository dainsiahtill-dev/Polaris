# 制图师失效根因与修法交接（2026-11-30）

**现象**：实测 L4-36/L4-37/L4-38 制图师 `scheduled 14/14/8，completed 0`，全部 `stale_working_state`。
等于这头兽不存在。

## 根因（第一性）

`engineering_cartographer.py` 的 stale 判据用 **`workspace_revision`** 作为
「candidate 身份」。但 **Director 在 build 中每轮都改 revision**（正常迭代），
所以画完必然过时 → 恒拒。

而**契约**（`test_cartographer_advice_sent_only_for_the_candidate_that_was_drawn`）
要求：**只注入"被画那个 candidate"的制图**。

二者矛盾：revision 太细（每轮变），契约太粗（跨候选）。

## 正解

**candidate 身份 = `verification_seq`**（一次验证 = 一个候选），不是 `workspace_revision`：

- build 中 revision 变、`verification_seq` 不变 → 画**仍属于同一候选** ✓（可注入）
- failed / 新验证后 `verification_seq` 变 → 旧画**失效** ✓（契约满足）

**这不是放宽契约，是修正「candidate」的定义** —— 契约的意图（不注入*别的候选*的制图）完全保留。

## 需要联动（否则 20+ 测试红）

`working_state` 与所有**手工 fixture** 都要带 `verification_seq`：

- `current_facts()` 输出 `verification_seq`（最后一个 `verification_completed` 的 seq）
- `facts_for_run_card()` 的 `working_state` 带该字段
- `validate_current()` 的 key 从 `workspace_revision` 改为 `verification_seq`
- **所有手工构造 `working_state` 的 fixture**（test_engineering_cartographer*.py 等 20+ 处）
  补 `verification_seq`

## 已验证的前置结论

- 放宽 revision 拒 → 破契约（实测）
- 同步画 → 跳过 `retire_delivered_probe` → 旧画注入（实测）
- 触发时机改 passed → 仍失败（实测）

**唯一可行**：身份定义修正 + fixture 联动。

## 相关

合并蓝图 `POLARIS_FOUNDATION_ROOT_CAUSE_MERGE_20261128.md` §6 判据
「失效可观测」——制图师恒拒正是"失效不可观测"（只有 rejected 计数，没有"为什么追不上"）。
