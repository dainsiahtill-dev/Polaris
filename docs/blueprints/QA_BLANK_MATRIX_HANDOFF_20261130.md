# QA 交白卷（blank matrix）修法交接（2026-11-30）

**现象**：实测 L5-43 / L5-44 —— QA 做了 **83 turns、读 34 次源码、跑 90 条命令、
`report_review` 3 次**，全部交 **`placeholder`**（`clause_findings` 空 / 全 unknown）。
不是读不够，是**模型层拒绝裁决**。

**已试无效**：裁决要求前置、点名 `placeholder`/`interim`/`provisional`、逐条条款模板。

## 正解（产品层，已验证方向）

`engineering_tools.py` 的 `report_review` 执行处**拒绝白卷**：

```python
clause_findings = normalize_clause_findings(args.get("clause_findings"))
if self.review_clauses and not clause_findings:
    raise ValueError("report_review 必须逐条填写条款；交白卷算未裁决")
```

- 放行**全 unknown 但有条目**（契约原意：QA 诚实说"判不了"）
- 拒绝**完全空**（实测的白卷）

## 必须联动（否则测试红）

1. `test_engineering_qa_execution` 的 `report_review` fixture 需带 `clause_findings`，
   且 **clause 文本必须匹配** `extract_goal_clauses(command.instruction)`（用
   `command.instruction` 原文最稳）。
2. 该测试的 `command` 构造要**放到 enqueue 之前**（否则 UnboundLocal）。

## 实测代价（2026-11-30）

产品校验实现后，**96 条测试红** —— 因为它们都用"交白卷"的 fixture。
这不是局部改动：**QA 白卷校验需要 96 个 fixture 联动**（每个 report_review
都要带与 `extract_goal_clauses` 匹配的 clause_findings，evidence 用真实 call_id）。
已回退保绿。**必须与重构 Agent 的 fixture 一并做**。

## 若仍不行

说明模型连"调 report_review 填模板"都不做 → 需要 **function-calling 硬约束**
（只广告 `report_review` + `tool_choice` 强制，wire 层已实现，见
`engineering_loop.py` 的 QA 收尾分支），或**换更强的 QA 模型**。

## 相关

- 超预算已闭合：QA 不延长 deadline + 首次验证提前到 15%（实测 5409 → 4950/5024s）
- 制图师：`CARTOGRAPHER_CANDIDATE_IDENTITY_HANDOFF_20261130.md`
