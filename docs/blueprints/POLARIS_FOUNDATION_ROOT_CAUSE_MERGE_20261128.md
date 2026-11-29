# Polaris 底座完善与重构方案

2026-11-28 · 合并稿。**Polaris 存在的目的，是把客户想要的各种开发和逆向项目做出来。任务分解的首要价值，是让原本需要轮流完成的工作，可以交给多个 Director 和其他 Agent 同时推进。** 必要支线完成后，正式集成把成果变成一个产品。

本稿沿用两份材料。A 的[十项底座责任与实施蓝图](POLARIS_FOUNDATION_FIRST_PRINCIPLES_20261128.md)提供覆盖检查方法。B 的 L0 至 L8 根因树解释已有失败怎样影响交付。两者共同检验下面这条项目生产链。

## 0. 从客观工作量推导并行分工

**先有产品，才有工作量。** 给定目标、已有资产、可用环境和所需质量，就有必须完成的工作。正向开发包括实现客户行为和接通各部分。逆向项目还要查明目标行为、取得对照和排除错误假设。工作客观存在，拆法由 CE 设计。任务边界和精确工时取决于技术路线、复用程度与新发现。同一个项目，拆成一百张任务卡也可能处处等待。PM 先写清客户目标、已有资料和完成标准。CE 据此列全工作包、交付物和待研究的问题，并给出估算区间和不确定项。

**好的拆解同时回答三个问题。**

| 问题 | 回答 |
|---|---|
| 整个产品还要做什么？ | PM 写清客户目标、已有资料和完成标准。CE 据此列全工作包、交付物和待研究的问题。工作分解结构覆盖必要的调查、研发、验证与最终集成。实验室可以组织同一方向的多项任务。 |
| 哪些工作今天就能同时开工？ | CE 写清每项任务的输入、输出和依赖，并标出写入边界与独占资源。没有现成答案的部分拆成有明确问题、对照和结束条件的研究任务。大型项目先发布覆盖全项目的版本，发现新工作时由 CE 修订受影响的部分。 |
| 再增加一个 Agent，能让客户更早拿到什么？ | 平台将已发布且前置满足的任务，与合适的 Agent、算力、设备、权限、工作区、模型名额和预算匹配。Director 可领实现或研究任务，其他 Agent 按职责领查证、测试或审阅。还有独立支线等待领取时，新增资源就有用武之地。大家都在等同一项上游结果时，优先推进那项工作。 |

**任务粒度取决于能否独立交付。** 一项任务要让执行者凭已给输入开始，又要让下游按约定接收结果。以缩短工期为目的时，重叠执行节省的时间需要超过新增的交接、验证和集成开销。预计耗时最长的依赖链给出工期下界，独占设备还会进一步限制并发。实验室按问题领域组织，Director 的数量随就绪任务和可用算力变化。

以 Spore 为例，可以先固定同一份生物设计、骨架与网格。一位 Director 研究骨骼与 IK，一位使用冻结姿态验证蒙皮，另一位使用固定网格验证涂装。三条支线可以同时推进。新的姿态发布后再做联合验证。所有必要支线完成后，正式集成把成果变成一个产品：集成 Director 接入同一版 Web 创造器，独立 QA 从编辑、涂装、试演一直走到保存重开。PM 在立项时定义的完成标准，到这里用于检验客户能否真正使用它。

工作量按同一基准下各项任务的预计投入汇总，工期则按依赖和可用资源排程。例如 Spore 历史目录登记了 13 个工作包和 77 项任务，其中 14 项没有列出前置，按任务个数计的最长依赖链有 19 项。目录能揭示并行机会，实际工时、资源竞争和本次交付的耗时还要测量。[历史任务图及计算假设](/home/dains/.polaris/research-vision-at3w3hij/task-graph.json)

---

## 1. 怎样检验交付与加速两项承诺

由上述价值链导出两项可以分别检验的承诺。

1. 给定目标、约束与授权，**自主产出可运行、可独立验收、可由第三方复核**的产品。
2. 存在可独立求解的工作时，**增加算力能缩短合格交付时间**。

B 提出下列三项单次运行的工程条件。A3 说明实现需要足够预算。要证明增加算力缩短工期，还需要可并行的任务、可用资源、成功的集成，以及同范围串行与并行的实测对照。

| 交付条件 | 本批试验的具体做法 | 可观察的失败 |
|---|---|---|
| **A1 独立接受** | QA 独立检查当前候选。B 的资格试验另要求不同模型，并隔离 client、熔断、预算和角色上下文 | 实现者自报直接结算为通过，或物理请求、预算及裁决记录不符合本批隔离约定 |
| **A2 无人介入** | 失败可**自愈或诚实终止**，不需要人 | 失败后无自动恢复且无明确 fail-closed |
| **A3 产物存在** | 在授权预算内形成可运行、可复核的产物 | 只有计划或完成声明，缺少对应产物或正常入口无法运行 |

第一项约束交付质量，第二项衡量并行分工带来的收益。

---

## 2. 单次交付失效的根因树（B 的 L0 至 L8）

以下保留 B 从验收故障向下追因的原始层次。这里的 L0 是可靠性交付的诊断起点，项目为何需要分工见第 0 节。

```
L0  目标：无人介入 + 独立接受
L1  公理：A1 独立 / A2 自愈 / A3 存在
L2  要求：独立模型、独立熔断、独立预算、强制裁决、FS 有界、工具链可移植
L3  机制缺陷：角色不独立 / 能力未断言 / 验收不是独立阶段
L4  抽象缺陷：执行单元选错（turn 而非 role）/ 环境当成细节 / 没有"证据"概念
L5  第一性：授权-执行 / 策略-能力 / 声明-事实 未分离
L6  共同根：用「约定」代替「机制」
L7  为什么：系统是「开环」的（无自我检验回路）
L8  统一：word（说的）与 deed（做的）未分离 —— 系统把 word 当 deed 用
```

**L8 的三个面孔**（对应 A 的三组责任）：

| 未分离 | word | deed |
|---|---|---|
| 授权 / 执行 | 谁说它可以动 | 它实际动了什么 |
| 策略 / 能力 | 宿主说要做 | 底材实际能做 |
| 声明 / 事实 | 模型说什么 | 宿主观测到什么 |

**B 对所研究失败路径的根因假设**

> 当某条路径仅凭声明推进状态，且没有从实际效果回读时，错误假设就可能被当作完成事实。应按具体路径用反例验证这一判断。

---

## 3. 三根因 → 十责任映射（A 的清单是根因的投影）

A 的十项责任用于检查平台能力的覆盖面。B 的三个故障根因会横跨多项责任，下表标出相应的排查位置。具体客户项目的任务数量和并行关系由 PM 文档及 CE 拆解确定。

| 根因 | A 的责任 |
|---|---|
| **R1 授权-执行未分离** | 5 规划拆解、7 并行/恢复/隔离、10 开放扩展 |
| **R2 策略-能力未分离** | 2 身份存储生命周期、3 权限工具效果、4 模型上下文知识 |
| **R3 声明-事实未分离** | 1 客户目标与验收、6 算力预算、8 工件证据集成、9 实时观察、（10 部分）|

同一根因由一个负责模块修复，可同时改善多条责任。十项责任用于查漏。实际研发能否并行，取决于任务的输入、交付边界和资源是否独立。

---

## 4. 产品的因果顺序与当前版本的上线顺序

| 问题 | 产品设计 | 当前版本放行 |
|---|---|---|
| 先解决什么 | **PM 明确项目范围，CE 识别全量工作和可并行支线** | **先用真实单任务证明产物、验证与独立裁决能可靠结算** |
| 为什么 | 可领取的独立任务决定新增算力能投到哪里 | 若当前版本不能稳定区分提交、通过与失败，扩大并发将同时扩大返工与误判的风险 |

**排序依据沿用 B 原稿记录的约 32 个项目样本。**

- **17 PASS（53%）**
- 首要失败 = **验收环节**（QA 占位 / 熔断 / provider 超时），**不是**缺计划
- 修复链：角色 client 不分 → 熔断连坐 → invoke 超时 → 裁决要求前置（**已做 5 环，未闭合**）

工作分解与单任务验收可以同时设计和验证。按 B 报告的故障，正式开放批量领取前，先在固定的代表任务上证明确实能接受合格候选、退回不合格候选。随后用同一份完整计划检验更多 Director 是否带来有效并行。

两种顺序分别回答“为什么需要这些能力”和“当前版本先放行什么”。

```
产品：客户目标 → 盘点必要工作 → 分解任务并标明依赖 → Agent 并行领取 → 成果合流 → 客户产品
放行：0 固定现状 → 1' 单任务验收闭环 → 1 发布完整计划 → 2 领取与资源 → 3 集成 → 4 总控 → 5 实测收益
```

大型项目的第一道调度条件是 PM/CE 已经发布覆盖目标范围的计划。单任务验收闭环是当前版本开放规模化执行的可靠性前置。扩大真实并发前，计划要能指出今天可同时开工的独立支线。其余工作都在等同一项上游结果时，新增 Agent 先用于推进那项上游。

---

## 5. 合并实施计划（每批可单独否决）

沿用 A 的「放行证据 / 失败撤回」结构，插入新批次 1'：

| 顺序 | 最小可交付 | 放行证据 | 失败撤回 |
|---|---|---|---|
| **0 · 固定现状** | 列清写入者；冻结源码/配置/权限/样本 | 真实 direct 任务交付 + 中断后效果核对 | 按原始身份修复并复测同一反例 |
| **1' · 闭合验收** | 按本批约定为 QA 隔离 client、熔断、执行时间和角色上下文，并把裁决绑定到当前候选 | 同一候选上核对 QA 的实际身份、有效证据及裁决。合格样本能通过，占位报告和不合格样本会被退回 | 停止新策略准入，回到已验证的 QA 配置。在途裁决仍按原候选和证据处理 |
| **1 · 全项目计划** | PM 定义客户目标、范围和完成标准。CE 发布同一计划的工作包结构、任务依赖和工作量估算，注明输入输出、资源与不确定项 | 在约定的两支线样例上，发布前零项可领。发布后可查询哪些任务能同时开工、集成在等谁。漏掉客户要求、循环依赖或不兼容的输入能被发现。重启同版，重复提交只生效一次 | 关闭新计划准入，已发布版本保留可查，direct 按原约定 |
| **2 · 领取与资源** | 空闲 Director 和其他合格 Agent 按能力与权限领取就绪任务，绑定执行尝试、共享名额及隔离工作区 | 竞争同一任务或最后一个名额最多一方成功。两个独立任务和两份合适名额可同时推进。仅有一条上游阻塞其余任务时，空闲 Agent 被导向该上游。预留后崩溃可对账 | 停发新尝试，核对在途任务与名额 |
| **3 · 成果合并** | 版本化成果；集成 Director 采用；独立 QA 验收集成候选 | 局部通过 + 故意不兼容组合都保留；组合失败能定位 | 保留原工件/候选/裁决；选上一已知版本重试 |
| **4 · 接上总控** | 快照 + 推送；上层消费投影；Agent 下钻 | 浏览器从领取跟到释放与 QA；重复/断线/越权不可见 | 关新投影入口，事实写入仍归原 owner |
| **5 · 验证收益** | 单 vs 多 Director；正向/逆向/留出项目 | 两侧独立接受；延迟/费用/失败可第三方复核 | 撤回新调度或选模默认 |

---

## 6. 四条可靠性判据与一项并行收益对照

表中“现状”沿用 B 的样本记录。具体缺口按运行版本与复测结果更新。

| 判据 | 测法 | 现状 |
|---|---|---|
| **闭环存在** | 每次运行都有对自身的观测（卡死/证据/假设）| ⚠️ 看门狗已做。启动时写文件系统能力假设。不可打断等待者的脚本重放已通过：控制面记下 `run_stalled` 和 `stall_waiter_observed` 后返回，不加入等待者，也不尝试打断。这不是内核 D 状态重放。 |
| **word/deed 分离** | 结论只引用 `deed`；`word` 不能单独推出 `accepted` | ⚠️ 脚本对照已做。组请求时写一次 `instruction_sent`，哈希的是任务 user content，不是 system 或后续补充。该事件存在且与当前 `runs.instruction` 不同时，`accepted=false`、`project_outcome=unknown`，`checks_only` 也不能通过。没有该事件的旧运行仍兼容。`test_stored_instruction_change_cannot_keep_checks_only_acceptance` 已通过。这不是实机样本重跑。|
| **假设显式** | 每条假设是可校验的能力声明，不是默认 | ⚠️ 脚本对照已做。运行启动时只读 `/proc/self/mountinfo`，写 `filesystem_capability_asserted`。9p/drvfs 记为 `unsupported` / `io_timeout_enforced=false`。本地文件系统记为 `unverified`，不默认有界。这不是实机挂死重放。|
| **失效可观测** | 假设被击穿**有事件** | ⚠️ 部分（`run_stalled` 现在带 `hypothesis_breached` 和 `breach`。已知无超时文件系统为 `known_unbounded_io`，未断言为 `capability_not_asserted`。provider 超时仍写 `provider_timeout`。不可打断等待者会再写 `stall_waiter_observed`，`interruption_attempted=false`。这不是内核 D 状态重放。）|

检验平台的扩展价值时，冻结同一份计划、输入、能力与验收条件。先限一个 Director 执行，再开放多个合格执行者和对应空闲算力。记录合格交付总用时、实际重叠的执行、关键路径等待、交接与返工、费用。两边的产品均通过相同验收后，才计算本次加速比。工作包数或已关闭任务数单独无法给出这一结果。

名额投影把宿主空闲数记为 `local_upper_bound`。没有宿主记录的账户余量时，`dispatchable` 保持未知，来源写「账户余量未披露，不能确认可派数」。供应商只报请求数或 token 额度时，Agent 上限标为未披露。新鲜的 Agent 名额余量会先扣掉尚未计入的本地承诺，再与本地上界取较小值。订阅 8、宿主 6、占用 2、预留 1 时，本地上界是 3；余量已包含这 3 份承诺且仍余 5 时，确认可派 3。观测超过 60 秒，或时钟超前超过 2 秒，不确认。已确认余量为 0 时领取拒绝。供应商余额读取接口仍不存在，观测文件要由后续读取器写入。最后一个账户余量的拒绝发生在共享账本的写事务里。宿主上界不能填成已确认可派数。

---

## 7. B 原稿记录的修复与未闭合项

**已修并验证**（A1 链，5 环）：
- 角色 client 不分（QA 跑 Director 的模型）→ 修
- QA 熔断参数（5→25，60→15s）→ 修
- QA 熔断器独立命名 → 修
- invoke timeout 30→120s → 修
- 裁决要求前置 + 点名占位措辞 → 修
- 卡死看门狗 + 自动续跑 → 修
- KFS 跨宿主 FS（drvfs）→ 修（POSIX 回退）
- catalog 工具链（Go/Rust/Java + libjli）→ 修

**未闭合**：
- **A1 验收独立预算**：Director 挤占预留份额后，审查改用自己的预留时钟（`qa_execution_window`），帧结束恢复宿主截止时间。同一候选的脚本对照已通过：合格审查接受，占位报告和不合格审查退回。这不是新的实机样本重跑。
- **A1 失效可观测**：provider 物理超时现在写入 `provider_timeout`。挂起提供商的脚本对照已读到该事件。`run_stalled` 现在引用文件系统能力假设。不可打断等待者的脚本重放见下方。这不是新的实机样本重跑，也没有进入内核 D 状态。
- **A2 FS 能力断言**：启动时写 `filesystem_capability_asserted`。9p/drvfs 明确不支持可超时 IO。本地文件系统保持 `unverified`。内核 D 状态仍不可中断。看门狗只发取消信号，不加入等待者，也不尝试打断它。
- **A3 角色独立执行单元**：每帧写入 `role_execution_bound`。QA 批准必须引用当前帧的只读授权。审查使用自己的截止时间，取消事件也是独立对象，并由宿主取消转发。这不是独立进程，也不是实机样本重跑。
- **word/deed 分离**：组请求时的任务 user content 现在写入 `instruction_sent`。存储指令被改掉后不能保持 `accepted`。占位报告和 `completed≠accepted` 仍由既有验收门处理。这是脚本对照，不是实机样本重跑。
- **A 的第 5 批调度重叠对照**已有可复核计时，见第 9 节。实机模型加速比仍未测，选模默认未改。第 4 批的隔离浏览器闭环见第 9 节。1' 的脚本对照也见第 9 节。计划发布、同库领取和裁决的已落地范围也见第 9 节。
- 实时名额投影里的 `rate_limited` 以前到不了 `status.capacity`。发布校验把布尔标记当成非法嵌套字段，事件在进入频道前被拒绝。现在同一份宿主投影可以发布，非布尔值和其他字段上的布尔值仍拒绝。`test_live_capacity_projection_with_rate_limit_can_publish` 先失败后通过。这是脚本对照，不是实机推送重放。
- **账户可派数**：宿主空闲数只作为 `local_upper_bound`。没有账户观测时 `dispatchable` 仍是未知。新鲜同单位余量扣掉未计入承诺后可以确认可派数；请求数或 token 额度不确认 Agent 上限。已确认余量为 0 时拒绝领取。供应商余额接口仍不存在。最后一个账户余量在共享账本写事务里只放行一份。实机模型加速比仍未测，选模默认未改。
- **可开工配对**：工程视图现在带 `starts`。确认开工数只在账户余量已确认、且所需执行者状态可读时给出；没有已授权执行者时确认开工数是 0，不把宿主上界写成已确认开工数。授权读失败保持未知，不抛错。调度总控名额区显示确认开工数和本地开工上界，缺字段不报错。断线后确认开工数改为未知。供应商余额接口仍不存在。`test_engineering_start_pairs.py` 与 `test_engineering_work_plan.py` 共 51 项通过，调度前端 20 项通过。这是脚本对照，不是实机模型重跑，也不是加速比测量。
- **确认配对才派工**：`dispatch_ready` 只为 `starts.confirmed` 中的配对新建领取。账户余量未知时不新开尝试，已经预留的尝试仍继续观察。资源池别名计入同一物理名额。没有工程日志的新执行者视为空闲，工作区不存在则不能开工。未记录余量时并发派工先看到零尝试，写入新鲜 Agent 余量后两个独立任务各保留一份。`test_engineering_start_pairs.py`、`test_engineering_work_plan.py`、`test_engineering_capacity_admission.py` 与 `test_shared_capacity.py` 共 75 项通过。供应商余额接口仍不存在。这是脚本对照，不是实机模型重跑，也不是加速比测量。
- **分池账户余量**：多个资源池时，未带 `pool_id` 的账户读数不再确认总可派数；每个池只吃带自己 `pool_id` 的新鲜 `agent_slots` 读数，全部确认后总数才是各池可派数之和，否则总数未知。开工配对按该池已确认可派数裁剪，未确认的池不配成已确认开工。`test_shared_capacity.py`、`test_engineering_capacity_admission.py`、`test_engineering_start_pairs.py` 与 `test_engineering_work_plan.py` 共 78 项通过。供应商余额接口仍不存在。这是脚本对照，不是实机模型重跑，也不是加速比测量。
- **别名账户读数**：带资源池别名的账户读数确认的是同一个物理池。该池已确认可派数为 0 时，用别名领取也会被拒绝，另一个已确认有余量的池仍可领取。`test_alias_reading_confirms_the_physical_pool_and_refuses_a_zero_remainder` 已通过。供应商余额接口仍不存在。这是脚本对照，不是实机模型重跑，也不是加速比测量。
- **分池零余量拒绝**：一个资源池自己的已确认可派数为 0 时，领取该池会被拒绝，不能借用另一个池已确认的剩余名额。该池余量未知时仍不把未知当成 0。`test_confirmed_zero_pool_is_refused_while_another_pool_still_has_slots` 与既有共享账本测试已通过。供应商余额接口仍不存在。这是脚本对照，不是实机模型重跑，也不是加速比测量。
- **领取入口分池拒绝**：工程领取在共享账本预留之前拒绝已确认可派数为 0 的池，别名和规范名都抛既有 `ValueError("capacity exhausted")`，不写项目尝试；同一物理池同时有规范名和别名读数时该池保持未知，不把未知当成 0。`test_zero_pool_claim_refuses_alias_and_canonical_names_before_the_ledger` 与 `test_canonical_and_alias_readings_leave_that_pool_unknown` 已通过。供应商余额接口仍不存在。这是脚本对照，不是实机模型重跑，也不是加速比测量。
- **关键链优先**：多条支线都能开工时，再增加一个 Agent 先指向当前最长未完成依赖链上的就绪任务，其余支线仍可同时领取。链长按未完成任务个数计，不把估算工时写成加速比。`test_one_more_agent_is_pointed_at_the_longest_unfinished_chain` 已通过。这是脚本对照，不是实机模型重跑，也不是加速比测量。
- **QA 模型占用**：独立审查使用模型时，在启动前占用自己的资源池名额，不借用另一池的余量。该池已确认可派数为 0 时抛既有 `ValueError("capacity exhausted")`，不启动运行。审查结束或启动失败后释放该名额。`test_qa_model_review_does_not_start_when_its_pool_has_no_confirmed_slot` 与 `test_qa_model_review_holds_its_slot_until_the_run_ends` 已通过。供应商余额接口仍不存在。这是脚本对照，不是实机模型重跑，也不是加速比测量。
- **限流池领取拒绝**：工程领取在共享账本预留之前拒绝限流池，抛既有 `CapacityRateLimitedError`，不写项目尝试。另一个未限流的池仍可领取。`test_rate_limited_pool_claim_refuses_before_the_ledger` 已通过，`test_engineering_host_capacity.py` 10 项通过。供应商余额接口仍不存在。这是脚本对照，不是实机模型重跑，也不是加速比测量。
- **限流池新增可派数**：已知限流的资源池新增可派数记为 0，已占用和本地上界继续显示。另一个未确认的池仍保持未知，总数也不把未知写成 0。只有限流池时总数是 0。领取入口仍先抛 `CapacityRateLimitedError`，不把限流写成普通耗尽。断线后页面撤下这个 0。`test_rate_limited_pool_confirms_zero_new_slots_without_an_account_reading`、`test_only_rate_limited_pool_confirms_zero_new_slots` 与 `test_live_capacity_projection_with_rate_limit_can_publish` 已通过。`quota.test.ts` 与 `DispatchConsole.test.tsx` 15 项通过。供应商余额接口仍不存在。这是脚本对照，不是实机模型重跑，也不是加速比测量。
- **设备等待**：空闲 Agent 没有任务要求的设备时，未开工原因写成「等待」加设备名，不写成没有匹配的执行者。待领取任务行显示这条原因。三个空闲 Agent 等「取样设备」时确认开工数是 0。`test_idle_agents_without_the_required_device_leave_the_task_waiting_for_that_device` 已通过，`test_engineering_start_pairs.py` 10 项通过。`dispatchLedger.test.ts` 5 项通过。这是脚本对照，不是实机模型重跑，也不是加速比测量。
- **今天可开工**：问题「哪些工作今天就能同时开工」不再把缺设备的任务列进此刻可领。该任务改到「在等谁」，并带上等待原因。`DispatchConsole.test.tsx` 与 `dispatchLedger.test.ts` 共 18 项通过。这是脚本对照，不是实机模型重跑，也不是加速比测量。
- **分池余量展示**：调度总控的名额行和三维图保留每个资源池自己的可派数与来源。总可派数未知时，已确认的池仍显示自己的剩余名额，未确认的池写自己的来源，不再套用总未知文案。断线或没有实时观测时，各池来源改成当前无法确认的原因。`quota.test.ts`、`dispatchGraph.test.ts`、`DispatchConsole.test.tsx` 与 `useDispatchPlan.test.tsx` 共 31 项通过。供应商余额接口仍不存在。这是脚本对照，不是实机模型重跑，也不是加速比测量。
- **总控关系**：调度三维图只在确认开工数为数字时画出任务到执行者的「确认开工」线，并连到配额池。余量未知时即使本地配对存在也不画分配线。账本里的可领任务也只在这时标明已确认开工配对。`dispatchGraph.test.ts` 与 `dispatchLedger.test.ts` 共 12 项通过。这是脚本对照，不是浏览器重放，也不是加速比测量。
- **宿主导出采纳**：客户端产物路径、父配置和目的地仍被拒绝。只带 workspace 的提交不会返回成功。合并目录来自宿主配置 `engineering_integration_destination`，未配置时路由返回 422，不从请求体取目录。产物导出只在本进程已注册的 worker 身份下读取冻结输出，未注册身份不返回成功。两个已注册 ASGI 进程上的 HTTP 导出、提交、裁决和合并已通过 `test_engineering_work_worker_http.py`：子运行校验候选经 `/worker-artifacts` 回到父进程，父目录 `delivery/answer.txt` 等于子运行写出的 `ready`。

**样本**：~32 → 17 PASS（53%）。**首要失败模式已从"QA 占位"转为"provider 层 + 验收预算"。**

---

## 8. 第一性结论

1. **为什么存在。** 为客户开发或逆向重建各种项目。目标一旦确定，就有需要完成、可以调查和估算的工作。
2. **为什么分解。** 拆法由 CE 设计。分解把客观存在的工作变成可分配的独立交付单元。依赖图揭示今天能同时开工的支线，以及必须等待的关键路径。任务卡数量本身不带来并行。再增加一个 Agent 的价值，取决于是否还有独立支线可领。大家都在等同一项上游结果时，优先推进那项工作。
3. **为什么要有平台。** 平台把一份已发布计划匹配到多名 Director、专项 Agent 和不同来源的可用算力，管理领取与交接，并在必要工作完成后正式集成出一个产品。
4. **怎样知道成功。** 在客户的正常使用路径上独立验收集成产品。用同一计划的串并行对照衡量额外算力的收益，再用 L1–L12 的 120 个内部项目检验跨项目稳定性并保留可复核的失败样本。

A 的十项底座责任用于检查上述机制是否齐备，B 的根因树用于定位它们为什么失效。第 7 节的文件系统观测属于具体宿主的可靠性约束，按必需能力探测并记录结果，保持其适用范围。

---

## 9. 2026-11-28 已接入主线的范围

写入者仍只有 `EngineeringRunService`。计划、任务和尝试记在工作区原有的 `sessions.sqlite3`。这三张表在第一次计划读写时创建，会话库初始化不创建它们。`workflow=direct` 不读计划，也不因没有计划而拒绝开工。计划快照的读取不占用工程写锁。直接运行持有该锁时，已发布计划的可领清单仍然可读。

调度总控是工程工作台旁边的只读投影，默认进入的仍是工程工作台。它回答三个问题，并给出计划版本、此刻可领的任务、每项未完成工作在等谁、再增加一个 Agent 时的判断，以及 QA 对 PM 完成标准的验收状态。名额显示为未接入。实时推送显示为未接入。页面上没有领取或提交。点「打开工程控制台」回到原来的单 Agent 工作台。多份计划并存时必须先选定一版；选定之后仍可改选，可领清单只来自当前这一版，不把几版合成一张。未选定不显示为未发布。

`src/backend/polaris/cells/roles/runtime/tests/test_engineering_work_plan.py` 10 项已通过。覆盖未发布为空、三条支线可领而集成等待、重启同一版本、请求键重放与冲突、缺标准、依赖环、不兼容输入、共享写入边界、同一任务只有一个领取者、`slots=1` 与 `slots=2`、一百张卡仍只等一个上游、声明不能当证据、集成失败定位到原任务、验收候选必须等于已接受的集成候选、迟到提交不生效、效果未知时不能再领。同一测试也走了 HTTP：未发布读取返回空清单，重复发布只生效一次，冲突为 409，非法计划为 422，并且不因此创建 direct 运行。写锁被占用时，服务读取和 `GET /v2/engineering/work-plans` 仍返回已发布的可领清单。前端 `DispatchConsole.test.tsx` 与既有工程入口测试已通过，其中包括读取失败时三个问题仍在、可领任务与等待关系标为未知、且不显示成未发布。已在运行中的 `http://127.0.0.1:6688/` 打开调度总控。该实例当时对 `/v2/engineering/work-plans` 返回 404，页面因此没有某一版计划的可领清单；三个问题、未知状态、名额观测未接入和实时推送未接入都在，页面没有领取或提交。这次浏览器观察不是第 4 批的实时推送证据。

自然语言目标可以编译成一份带研究任务的全量计划，并只修订受影响的任务后另存一版。领取会核对能力、权限、设备和工作区；共享订阅余量读不到时拒绝领取，不补造名额。声明式证据和与当前候选不一致的版本会被退回。调度总控用 Three.js 画已读到的任务，五个名额分开显示，未知值写出来源。点到真实运行身份才进入原来的工程工作台。这些当时还不是第 4 批的实时推送闭环。第 4 批后来的浏览器闭环见本节约末。第 5 批的脚本化墙钟对照也见本节约末。那不是实机模型收益。

下面几项的放行状态：

- 1'：QA client 与熔断按角色分开，审查在 Director 挤占预留份额时使用 `qa_execution_window`，帧结束恢复宿主截止时间。`test_engineering_qa_field_comparison.py` 在同一候选上核对了 QA 身份、证据和裁决：合格审查接受，占位报告与不合格审查退回。按该脚本对照放行。没有重跑实机样本。
- 责任 2 的同名任务：两个工作区各有 `same-task`。取消、快照和恢复请求只命中原工作区及原运行。另一工作区的待执行行保持不动。把甲的库字节写进乙的同一数据库文件后，乙的快照和观察拒绝，不接管甲的运行。共享名额里相同 `attempt_id` 的释放只释放原工作区租约；用甲的工作区配乙的请求键会被拒绝。打开页面时，运行编号相同但工作区不同不会在当前页本地打开。先去掉工作区断言看到三项失败，再恢复后 `test_engineering_workspace_identity.py` 3 项与 `boundInstance.test.ts` 8 项通过。这是脚本对照，不是实机模型重跑，也不是浏览器重放。
- 第 2 批：HTTP/CLI 宿主组合 `create_engineering_service` 默认挂上共享名额。根目录优先读 `KERNELONE_ENGINEERING_SHARED_CAPACITY_ROOT`，否则用实例家目录旁的 `engineering-shared-capacity`。账本缺失时按已加载的 LLM 提供商并发写一份私有策略；读不到提供商时只放一个 `engineering` 名额，不把调用方 `slots` 补成权威。直接构造且未挂 admission 的 `EngineeringRunService` 仍按调用方 `slots` 计数，供既有单库测试使用；配置了共享根但没挂 admission 时领取仍拒绝。新领取仍只绑定 `.polaris/runtime/engineering/claims/<attempt_id>` 和 UTF-8 `CLAIM.json`，不启动进程。`test_engineering_host_capacity.py` 5 项已通过：宿主上限盖过调用方 `slots`，两份宿主名额可同时领两项，最后一个名额跨工作区只有一方成功，预留进程消失后对账释放且不启动进程，没有项目行的预留租约也被释放。这是脚本对照，不是实机模型重跑。按该对照，第 2 批的领取、共享名额和崩溃对账已放行。领取仍然不会为每张任务卡启动进程。
- 第 3 批的后半：两个已验证工作区可以收成父工作区的一个候选，`test_two_verified_checkpoints_materialize_and_submit_the_exact_parent_candidate` 已通过。同一导出路径字节不同的组合会被拒绝，`integration_conflict.path` 记下冲突路径，子文件和已接受的分支裁决保留，不创建 `parent/delivery`。`test_incompatible_worker_files_are_retained_and_the_conflict_names_the_path` 已通过。同一测试在合并后提交验收尝试，并由 `review_integrated_candidate` 启动独立 QA：宿主检查核对标记文件摘要，QA 身份为 `You are QA`，审查绑定到该候选后 `product_outcome` 为 `accepted`。操作者裁决在审查前仍是 `unverified`。这是脚本对照，不是实机模型重跑。冲突后 `retry_known_integration` 只能采用已记录的 `retained_sha256`。拒绝版本不能被选中，也不会提前创建 `delivery`。选中已知版本后，`shared.txt` 摘要等于该版本，分支裁决仍是 `accepted`，子工作区的后续改写不被带入。这是脚本对照，不是实机模型重跑。按该对照，第 3 批的合并、定位、独立 QA 和已知版本重试已放行。
- 第 4 批：隔离浏览器已从领取跟到释放和独立 QA。栈只占用 `18121`（NATS）、`18122`（后端）、`18123`（前端）和 `18124`（脚本化提供商），没有占用 `49977/5173/59977/6688/4222/9420`，也没有 `--register-instance`。`playwright.dispatch.config.ts` 跑 `src/frontend/e2e/dispatch-ledger.spec.ts`，结果是 `1 passed (19.1s)`。选定计划 `batch4-plan-1795902068118` 的集成任务和验收任务都已接受。操作者裁决后页面仍显示「独立验收未证」，验收任务留在等待审核，不进入已闭合。随后同一隔离后端上的 director/QA 工程运行提交了原生 `report_review`，`independent_qa` 为 `verified` / `engineering_run`，产品结果为 `accepted`。重复修订没有把 `other-revision` 放进当前账本。断线后未闭合任务没有显示成已闭合。另一工作区页面看不到本工作区任务。这是脚本化提供商上的浏览器闭环，不是实机模型重跑。证据在 `~/.polaris/audits/dispatch-batch4-20261129/evidence-batch4.json`。按该浏览器闭环，第 4 批已放行。
- 第 5 批：同一拓扑的正向、逆向、留出三份冻结计划，各自先限一个 Director，再开放两个空闲名额。单名额臂在第一支线未提交时拒绝第二支线。双名额臂的脚本化提供商延迟调用实际重叠。两侧产品都由独立 QA 接受。费用读不到，记 UNKNOWN。返工为 0。交接为 3。本次实测：正向计划 `adec8f8eb2f4b28b5bcf451da1b0af5774182b048ad462bc8eafd00be0133691`，串行支线墙钟 4.141 秒、并行 2.338 秒、提供商重叠 0.616 秒、产品加速比 1.459；逆向计划 `4ee6062258f9c9f3b5c21e7077ebecdbf1b3ab1f261c6b98deee887e23486c99`，串行 4.200 秒、并行 2.416 秒、重叠 0.598 秒、加速比 1.369；留出计划 `8ec77add5ba2f9f4c0690ffc4657ba11b54e95ab58e7e9dca49af57ee463700c`，串行 3.803 秒、并行 2.468 秒、重叠 0.556 秒、加速比 1.280。三份串行重叠都是 0。证据在 `~/.polaris/audits/dispatch-batch5-20261129/evidence-batch5.json`。`test_engineering_parallel_benefit.py` 1 项通过，同次还跑了 `test_engineering_qa_working_state.py` 9 项，合计 10 项通过。这是工程 owner 加回环脚本提供商的墙钟对照，不是浏览器重放，也不是实机模型收益。不改变选模默认。按该对照，第 5 批的调度重叠测量已放行；实机模型收益仍未放行。
- 不可打断等待者重放：`test_engineering_stall_replay.py` 2 项通过。用 `asyncio.to_thread` 上一个永不释放的线程事件代表无法打断的等待，不是内核 D 状态。看门狗写下 `run_stalled`（`known_unbounded_io`）和 `stall_waiter_observed`（`waiter_state=uninterruptible`，`interruption_attempted=false`，`owner_yielded=false`）后在 1 秒内返回。运行状态改为 `interrupted` / `unknown`。等待线程仍活着。能响应取消信号的执行者记为 `yielded`，不会被写成不可打断。共享订阅账户余额仍未接入，页面保持未知并写出来源。提供商行显示宿主配置并发。断线时剩余名额不沿用旧数。工作区事件库写不返回时，看门狗把事实写到宿主 `stall-journal.jsonl` 后返回，不加入那次写入。`test_engineering_stall_replay.py` 3 项通过。前端 `DispatchConsole.test.tsx` 8 项通过。实机模型加速比仍未测。
- 名额与托管领取：`local_upper_bound` 是宿主空闲上界。没有账户观测时 `dispatchable` 保持未知。宿主记录的新鲜 Agent 余量可以确认可派数；调用方声明 `subscription_observed=true` 且余量为 0，或宿主确认余量为 0，领取都拒绝。供应商余额接口仍不存在。进程内 research 子运行必须带当前宿主权限策略；没有该策略时，运行行可能已写入，但 `run_started` 不会发生，父账本不投影 `run`。补上策略后，`test_dispatch_ready_concurrent_clicks_keep_one_real_attempt_per_delegated_worker` 通过，research 子运行投影到子工作区。`test_engineering_work_plan.py` 35 项通过。这是脚本对照，不是实机模型重跑，也不是内核 D 状态重放。

状态回放的新事件现在记下尝试的前一状态 `from`，以及同一事务里任务行的 `task_status` / `task_from`。旧事件缺这些字段时，总控显示「变化前未记录」或「任务变化前未记录」，不补造。`test_work_plan_snapshot_keeps_accepted_tasks_and_attempt_history` 核对了领取、提交、接受三段。`dispatchGraph.test.ts` 6 项通过。这不是实机模型重跑。

已接受成果换版时，只把依赖锥里已经接受的消费者标为 `recheck`。进行中的领取保持原状，无关支线保持已接受，旧尝试和旧候选保留。`test_upstream_version_rechecks_only_accepted_consumers` 已通过。这不是实机模型重跑。

研究假设证伪只闭合该研究任务，状态为 `falsified`。依赖它的产品任务继续等待，无关支线仍可领取，产品验收保持未接受。`test_falsified_research_closes_only_that_question` 已通过。这不是实机模型重跑。

领取时把依赖任务的当前状态、候选和证据引用冻成 `consumed_upstream`。没有这条记录时，派工请求写成 null，不把缺记录当成已接受结论。`test_claim_freezes_upstream_conclusions` 已通过。这不是实机模型重跑。

责任 8 的版本绑定：宿主在校验开始前，从冻结 QA 指令里的 `## Candidate and original goal` 读出 `acceptance_attempt_id`，写入验证 `input_binding.candidate_version`。闭合只认这份宿主戳，不回退到 QA 评审绑定。缺戳、戳与当前验收尝试不同、或同哈希历史报告，都不能关闭当前候选。先看到缺戳返回 None 的失败，再改到通过。`test_old_version_or_matching_hash_cannot_close_the_current_candidate`、`test_host_candidate_version_reads_only_the_frozen_identity` 和 `test_two_verified_checkpoints_materialize_and_submit_the_exact_parent_candidate` 已通过。同次还跑了 `test_engineering_file_facts.py`、`test_engineering_work_integration.py`、`test_engineering_parallel_benefit.py`，合计 13 项通过。这是脚本对照，不是实机模型重跑。

责任 4 的物理请求定位：`locate_physical_request_gaps` 从最终请求正文和来源定位两类缺口。系统或开发者消息，以及冻结指令里的 `Required tool: <name>`，若最终 `tools` 没有该名字，记为 `required_tool_missing`，来源是 `message:<index>` 或 `instruction`，请求位置是 `tools`。验证绑定里宿主写下的 `conclusion` 若被摘要重复，而当前用户消息没有这句，记为 `stale_conclusion`，来源是 `event:<seq>`。投影清单带上 `physical_gaps`。制图叙述在事实里带有物理请求和旧结论时，沿用旧结论会被拒绝，原因含来源事件号。没有显式 `conclusion` 的旧验证不会被当成结论。`test_physical_request_locates_missing_tool_and_stale_conclusion` 与 `test_narrative_reusing_old_conclusion_is_rejected` 已通过。同次还跑了制图、文件卡和命令卡测试，合计 57 项通过。这是脚本对照，不是实机模型重跑。

责任 1 的保存重开：条款同时声明编辑或保存，以及重新打开或 reopen 时，通过证据必须带宿主回执 `persistence: retained`。只证明页面打开的 `browser_observe` 不能关闭该条款，产品保持待验收。只声明展示页可打开的条款不受这条约束，平台不另造检查。闭合路径和实时审查都传入冻结条款。先看到 `goal_clauses` 参数不存在的失败，再改到通过。`test_page_open_cannot_close_a_declared_reopen_obligation` 已通过。同次 `test_engineering_qa.py`、`test_engineering_file_facts.py`、`test_engineering_work_integration.py` 合计 44 项通过。这是脚本对照，不是实机模型重跑。 随后收紧回执来源：QA 的 `tool_observed` `execute_command` 或 `read_file` 正文，以及宿主检查里命令卡的 `stdout_preview`，都不能关闭该条款。模型可以 `echo 'persistence: retained'`，或让验证命令把同一行打进输出。现在只认 `checks` 里 `call_id` 为 `verification-<turn>-<index>` 的 `execute_command`，且回执是检查内容本身的 `persistence: retained`，不是命令打印出来的字。先看到伪造命令不抛错，再改到通过。同文件 11 项通过。宿主现在会在声明了保存重开、并且 `.polaris/persistence-entry` 指向当前验证命令时，自己再跑两次进程：第一次带 nonce 保存，第二次去掉 nonce 读取。只有第二次读回的正文等于宿主 nonce，才把 `persistence: retained` 写进该检查内容，不从命令输出抄。只打印标记的命令不会盖戳。 探针目录不计入源码清单，验证状态仍是 `passed`。`test_engineering_host_reopen.py` 2 项通过。这是脚本对照，不是实机模型重跑。宿主创建运行时，只有 `RoleRunCommand.persistence_check` 且该命令属于 `required_checks`，才会写下 `.polaris/persistence-entry`。模型后来请求的命令，即使工作区里已经有同名入口文件，也不会盖戳。`test_engineering_host_reopen.py` 3 项通过。没有这张宿主钉时仍不盖戳，条款保持待验收。 随后把钉接到宿主入口：HTTP 请求体和 CLI 都不能另造 `persistence_check` 或入口文件。宿主只在 `engineering_persistence_check` 已配置、目标声明了保存重开、且该命令已在 `required_checks` 里时，才写入运行记录的 `scope.host_persistence_check`。盖戳只读这份记录。工作区里的 `.polaris/persistence-entry` 即使被改成另一条命令，也不能转移或伪造回执。`test_engineering_host_reopen.py` 7 项与 `test_http_create_uses_host_persistence_check_not_the_request` 已通过。这是脚本对照，不是实机模型重跑。未配置宿主检查时，声明了保存重开的条款仍保持待验收。逆向项目计划必须写明只读参照、适用输入域、比较方法、容差和反例。缺比较方法时不能冻结。完整五项可以冻结，编译入口也会带上这些字段。未声明逆向的既有计划仍按原字段集通过。`test_reverse_plan_must_fix_reference_domain_comparison_tolerance_and_counterexamples` 已通过。这是脚本对照，不是实机模型重跑。 逆向五项已进入验收指令。缺绑定，或裁决不引用比较方法与反例，不能关闭当前产品。正向计划的验收指令和关闭路径不变。`test_reverse_acceptance_instruction_must_bind_the_five_fields`、`test_uncited_reverse_verdict_cannot_close_the_current_product` 与正向独立 QA 对照已通过。这是脚本对照，不是实机模型重跑。 调度总控断线后保留上次观测时间，可派数改为未知，来源写「连接中断，不能确认可派数」。同一修订号重连不把预留再计一次，也不把旧可派数恢复成已确认。新的修订号才能恢复可派数。`useDispatchPlan.test.tsx` 7 项通过。总控读模型会读出逆向五项；缺比较方法不能当成正向计划显示。`DispatchConsole.test.tsx` 已通过。这是脚本对照，不是实机模型重跑。 责任 3 的外部工具授权：MCP 工具只有出现在宿主 `enabled_tools` 里，才会进入请求并允许执行。任务关键词或未授权的配置注入不能把 `mcp__` 工具送进 schema，也不能调用它。先看到未授权工具仍出现在 schema，再改到通过。`test_ungranted_mcp_tool_is_not_offered_or_executed` 与已授权的 `test_mcp_tool_reaches_the_model_and_fails_closed` 已通过。MCP 断线不再把整个角色打成未记录异常。失败写成工具观察，正文标明外部效果未知，调用不自动重放。宿主权限里没有 `mcp__` 名字时，不读取 server 配置，也不启动外部进程。关键词选出的未授权工具会被丢掉。`test_mcp_disconnect_is_a_failed_observation`、`test_empty_grant_does_not_load_mcp_servers` 与 `test_keyword_selection_cannot_add_an_ungranted_mcp_tool` 已通过。这是脚本对照，不是实机模型重跑。进程内 MCP 客户端不再只按 server 名缓存。缓存键包含 name、command、url、cwd、env、timeout 与解析后的工作区。同配置同工作区复用；不同工作区或不同 cwd/env 不共用。没有工作区的授权领取直接拒绝，不读取 server。调用路径去掉了对同步 `call_tool` 的内层 await，否则工作区键到不了真实调用。装配仍留在现有边界，没有为文件长度搬到 bootstrap。先看到 `_client_for` 不接受 workspace，再改到通过。同一工作区列目录和调用各建一个客户端，先看到 2 个再改到 1 个；另一工作区再增加 1 个。配置里的 category 被读配置丢掉后，已授权工具进不了请求，先看到领取结果没有 `mcp_tools`，再保留 category 与 timeout。服务端配置点名 `enabled_tools` 时，宿主授权不能把名单外的工具送进请求或调用。先看到 `write` 仍在 schema，再改到只留 `disasm`，调用 `write` 在进入 `call_tool` 前拒绝。未声明 `enabled_tools` 仍按类别选择。`test_mcp_workspace_isolation.py` 6 项与 `test_engineering_mcp_grant.py` 3 项通过。这是不启动真实 MCP 进程的脚本对照，不是实机模型重跑。

- **停用池**：宿主策略 `disabled: true` 确认该池新增可派数为 0，已占用的租约仍可见，不编写解除时间。新领取和模型占用在共享账本预留前拒绝，错误是 `CapacityDisabledError`，项目尝试不写入。另一个未停用的池仍可领取。实时事件可以带布尔 `disabled`，非布尔值拒绝。调度总控名额行和三维池节点写出「停用」及来源。`test_disabled_pool_claim_refuses_before_the_ledger`、`test_disabled_pool_refuses_model_review_before_a_hold`、`test_disabled_pool_confirms_zero_new_slots_and_keeps_the_running_hold`、`test_disabled_pool_cannot_fill_a_confirmed_slot`、`test_live_capacity_projection_with_disabled_pool_can_publish` 与前端 `quota.test.ts`、`dispatchGraph.test.ts` 已通过。供应商余额接口仍不存在。这是脚本对照，不是实机模型重跑，也不是加速比测量。

- **模型与角色约束**：宿主策略 `subjects` 里停用或限流的模型、角色确认新增可派数为 0，不编写解除时间。委托领取按 grant 的模型和角色在共享账本预留前拒绝，错误是 `CapacityDisabledError` 或 `CapacityRateLimitedError`，不写项目尝试。另一个未受约束的模型仍可领取。QA 审查按角色 `qa` 在预留前拒绝。实时事件可以带 `subjects`，非布尔值拒绝。调度总控名额区和共享算力场景写出模型或角色、可派 0 和来源。断线后撤下这个已确认的 0。`test_disabled_model_confirms_zero_new_slots_and_keeps_the_running_hold`、`test_disabled_model_claim_refuses_before_the_ledger`、`test_rate_limited_qa_role_refuses_model_review_before_a_hold`、`test_live_capacity_projection_with_subject_hold_can_publish` 与 `test_engineering_start_pairs.py` 14 项已通过。前端 `quota.test.ts` 与 `dispatchGraph.test.ts` 已通过。供应商余额接口仍不存在。这是脚本对照，不是实机模型重跑，也不是加速比测量。

- **跨实例占用**：共享账本里其他工作区的未释放租约计入 `external_holds`，当前工作区自己的占用不重复计入。投影只给数量，不写出对方工作区路径或尝试编号。实时事件可以带这个非负整数，负数拒绝。调度总控名额区显示「其他实例占用」。字段缺失时保持未知，不写成 0。`test_other_workspace_hold_is_counted_without_naming_its_project` 与 `test_live_capacity_projection_can_publish_other_instance_holds` 已通过。前端 `quota.test.ts` 已通过。这不是供应商余额，也不是实机加速比。

- **责任 4 的短上下文**：工程循环用 `fold_window_for_run` 读宿主事件 `context_strategy_compared`。较短窗口验收率低于基线时，不按压力把折叠窗口收窄，保留未加压窗口。角色事件不能提供这份对照。最新宿主对照不再低于基线后，压力收窄恢复。没有对照时仍按原压力规则。先看到导入失败，再改到通过。`test_engineering_context_budget.py` 8 项通过。这是脚本对照，不是实机模型重跑，也不是加速比测量。供应商余额接口仍不存在。

- **责任 10 的外部副作用**：验收投影按当前 `session_id` 列出 `mcp__` 工具效果。观察正文含 `external effect unknown`，或调用尚未观察时，状态是 `unknown`，`replayed` 为 false，当前运行不能保持 `accepted`。另一运行的投影不带这条效果，自己的检查通过仍可接受。原运行的 `tool_observed` 历史仍可读取。先看到未知效果仍被投影成 `accepted`，再改到通过。`test_unknown_external_effect_cannot_close_its_run_and_stays_readable` 已通过。同次 `test_engineering_acceptance_systemic.py` 与 `test_engineering_qa.py` 合计 67 项通过。这是脚本对照，不是实机模型重跑，也不是加速比测量。供应商余额接口仍不存在。


- **责任 3 的物理效果**：显式空权限的 `write_file` 和 `execute_command` 在产生文件、run-output 或命令缓存前拒绝，错误含 `tool disabled`。授权根外的读写不改目标字节，错误含 `outside permission scope`。不可隔离命令在隐藏 `bwrap` 后拒绝，错误是 `WorkspaceSandboxUnavailableError`，不启动进程。调用附带工作区外 `extra_write_roots` 时，沙箱在分配 run-output 和命令缓存前拒绝。先看到这两条命令拒绝后仍创建 `run-output`，再把沙箱校验挪到分配之前。`test_engineering_permission_effects.py` 4 项通过。回执丢失后的写入仍由既有恢复先回读核对，不重放原写入；未观察命令不自动重放。`test_real_postrename_unknown_can_resume_without_replaying_original_write` 与 `test_unobserved_command_is_never_replayed` 已覆盖。同次 `test_workspace_sandbox.py`、`test_engineering_root_path_normalization.py`、`test_engineering_command_cards.py` 与 `test_engineering_atomic_write_effects.py` 已通过。这是脚本对照，不是实机模型重跑，也不是加速比测量。供应商余额接口仍不存在。

- **责任 10 的第二类项目**：逆向和 web 仍由同一个 `EngineeringRunService` 启动和恢复。宿主只授权 `read_file` 时，最终请求工具仍只有 `read_file`。未授权的 `browser_observe`、REA、IDA 不写入模型可见材料，也不标成已装配工具。已授权的适配器仍保留。中断后的未知命令由同一 `resume` 拒绝重放。先看到未授权名字进入最终请求，再按宿主授权收束材料。`test_engineering_second_project_owner.py` 2 项与 `test_engineering_project_profile.py` 6 项通过。这是脚本对照，不是实机模型重跑，也不是加速比测量。供应商余额接口仍不存在。

- **责任 10 的普通命令外部效果**：对账不再只认 `mcp__`。观察正文含 `external effect unknown` 的 `execute_command` 也列入当前运行的外部效果，状态是 `unknown`，`replayed` 为 false，验收不能保持 `accepted`。先看到这类命令仍被投影成 `accepted`，再把同一短语纳入查询。`test_unknown_command_effect_is_accounted_like_an_external_adapter` 已通过。同文件既有 MCP 对照仍通过。这是脚本对照，不是实机模型重跑，也不是加速比测量。供应商余额接口仍不存在。

- **责任 10 的逆向计划编写**：目标含「逆向」，或材料恰好是 `project_kind: reverse` 时，同一个 `author_work_plan` 拒绝只有目标、材料和完成标准的 PM JSON。参照、输入域、比较方法、容差和反例原样进入 `freeze_work_plan`。正向字段集不变。`test_declared_reverse_authoring_rejects_three_fields`、`test_declared_reverse_authoring_freezes_five_facts_unchanged` 与 `test_forward_authoring_still_rejects_reverse_fields` 已通过。同文件 18 项通过。这是脚本对照，不是实机模型重跑，也不是加速比测量。供应商余额接口仍不存在。

- **责任 5 的编译入口**：`publish_goal` 与计划编写使用同一判定。目标以「逆向：」或「逆向:」开头，或材料恰好是 `project_kind: reverse`，却没有五项事实时不能发布。完整五项进入冻结计划。目标后文提到逆向研究，仍按正向字段集发布。`test_publish_goal_keeps_declared_reverse_facts` 与 `test_incidental_reverse_mention_stays_a_forward_plan` 已通过。同次 `test_engineering_parallel_delivery.py` 已通过。这是脚本对照，不是实机模型重跑，也不是加速比测量。供应商余额接口仍不存在。

- **责任 6 的订阅读数**：容量投影和领取前会读取 `subscription-inbox.json`。缺文件不写观测，可派数保持未知。宿主分配来源不能当成账户余量。请求数或 token 读数仍不确认 Agent 上限。余量为 0 的读数在新建租约前拒绝。池可派数已确认且没有停用或限流说明时，`dispatchable_source` 写对应 `agent_slots` 读数来源，不复制宿主分配来源。读数给出的 Agent 上限写入池的 `subscription_limit`，宿主分配仍留在 `limit`。`test_projection_promotes_a_host_inbox_without_copying_allocation`、`test_allocation_source_inbox_does_not_become_an_account_remainder` 与 `test_zero_inbox_remainder_exhausts_before_a_new_lease` 已通过。同次 `test_engineering_capacity_admission.py` 与 `test_engineering_host_capacity.py` 36 项通过。这是脚本对照，不是实机模型重跑，也不是加速比测量。供应商余额读取接口仍不存在。实机模型加速比未测。内核 D 状态仍不可打断。

- **责任 9 的状态关系**：调度总览把待领取、待审核和已闭合连到各自的状态车道。已提交任务再连到提交人，标签是「提交待审」。确认过的池余量连到「闲置可派」，来源用读数来源。名额行把确认余量写成「闲置可派」，来源只取读数来源，宿主分配另写「分配来源」。先看到这两条关系缺失，再改到通过。`dispatchGraph.test.ts`、`dispatchLedger.test.ts` 与 `quota.test.ts` 已通过。这是脚本对照，不是浏览器重放，也不是加速比测量。供应商余额读取接口仍不存在。实机模型加速比未测。内核 D 状态仍不可打断。

- **调度总控分层**：已绑定工作区时，点「调度总控」先打开实时三维关系图和任务账本。没有工作区时才默认打开已校验的原版 `preview.html`。原文件哈希仍是 `df381c1b23c0d2b4cab6c4f8481128949b3f3f2fdc2eaef10b2922720ff3b04b`。宿主只在校验后追加工作台桥，不改原文件。样例身份没有实例、工作区和运行编号，仍留在预览自己的绑定缺口里。只有三项都存在时才进入原来的工程工作台。`DispatchReferencePreview.test.tsx` 与 `App.runtimeScope.test.tsx` 已通过。已打开的 `http://127.0.0.1:6688/` 没有工作区时，点「调度总控」后「原版交互预览」为按下。同一来源带 `workspace` 查询时，「工作区实况」为按下，并出现「调度总控三维任务」画布。390 与 1440 宽度的 `dispatch-reference.spec.ts` 在 5173 和 6688 都通过。这是页面接入，不是实机模型重跑，也不是加速比测量。预览里的任务和名额仍是离线样例。当前计划在「工作区实况」。供应商余额读取接口仍不存在。

- **自动宿主名额跟随提供商并发**：`open_host_shared_capacity` 只在策略文件全部来自 `host:llm-config` 或 `host:no-provider-concurrency` 时，按当前 LLM 配置更新池上限。手工来源不改。仍有未释放租约的池会保留。这个上限是宿主分配，不写入 `subscription-inbox.json`，也不能当成账户余量。`test_host_capacity_policy_refresh.py` 3 项通过。已运行的后端进程还没有重载这份代码。供应商余额读取接口仍不存在。实机模型加速比仍未测。


- **已发布计划消费刷新后的宿主池**：工程服务第一次打开共享账本后，后续计划视图仍会刷新自动策略。先看到提供商并发从 2 改到 7 后，计划视图的池上限仍是 2。改完后同一视图的 `limit` 和 `local_upper_bound` 是 7，来源是 `host:llm-config`，`dispatchable` 仍是未知，没有写入 `subscription-inbox.json`。手工来源策略仍不改。`test_published_plan_view_follows_a_later_provider_concurrency_change` 与 `test_host_capacity_policy_refresh.py` 3 项通过。这是脚本对照，不是已运行后端的重载，也不是账户余量或加速比。供应商余额读取接口仍不存在。实机模型加速比仍未测。

- **第 3 批修订后的客户入口**：冲突后的计划快照带出 `retained_version` 和 `rejected_version`。客户入口 `POST /v2/engineering/work-plans/{plan}/attempts/{attempt}/integrate-known-version` 只接受工作区和已知版本，目的地、父实例、权限和限额仍由宿主决定。客户快照里的拒绝版本返回 422，交付目录不出现；同一快照里的保留版本返回 200，`shared.txt` 摘要等于该版本，尝试状态是 `submitted`。客户端自带目的地，以及宿主未配置目的地，都返回 422。调度账本把保留版本写成「可选用」。`test_incompatible_worker_files_are_retained_and_the_conflict_names_the_path`、`test_known_version_route_rejects_a_client_destination_and_an_unconfigured_host` 通过。`dispatchLedger.test.ts` 与 `dispatchGraph.test.ts` 20 项通过。这次客户入口复用了冲突测试里的同进程对等适配，不是第二个已注册实例。供应商余额读取接口仍不存在。实机模型加速比仍未测。已运行的后端进程还没有重载这份代码。


- **第 3 批已知版本重试走已注册实例**：两个已注册工作区分别写出不同的 `shared.txt` 后，客户入口合并返回 422，交付目录不出现。计划快照给出保留版本和拒绝版本。拒绝版本再次返回 422。保留版本返回 200，交付文件摘要等于快照里的保留版本，两个子工作区后续改写仍留在各自目录。调度图把冲突尝试连到任务，标签是「可选用已知版本」。`test_two_registered_workers_retry_the_retained_version_through_the_customer_entry` 通过。`dispatchGraph.test.ts` 与 `dispatchLedger.test.ts` 21 项通过。这是已注册进程的客户入口，不是实机模型重跑，也不是加速比。供应商余额读取接口仍不存在。已运行的后端进程还没有重载这份代码。

- **第 3 批已注册路径的独立验收与旧候选反例**：同一客户入口在保留版本提交后，先领取 `accept-old`，提交拒绝版本，证据是 `declaration:placeholder`。`review-integrated` 返回 422，原因是候选不等于已接受的集成候选。父进程 `runs` 行数不变，没有为了反例再开写入者。产品结果仍不是 `accepted`。操作者批准同一占位声明返回 `applied=false`，原因是 `insufficient_evidence`，产品仍未接受。拒绝任务重开后，保留版本才走 `accept-try`。父进程 `POST .../review-integrated` 跑当前候选的独立 QA，身份核对和宿主摘要通过后，产品结果为 `accepted`，独立 QA 为 `verified` / `engineering_run`。同一当前 QA 运行重复绑定返回 `replayed=true`，产品保持接受。`test_two_registered_workers_retry_the_retained_version_through_the_customer_entry` 已通过，`1 passed in 18.59s`。这是已注册进程的脚本对照，不是实机模型重跑，也不是加速比。供应商余额读取接口仍不存在。实机模型加速比未测。内核 D 状态仍不可打断。已运行的后端进程还没有重载这份代码。

- **调度总控的关闭受阻原因**：后端任务行的 `failure` 现在进入读模型。账本把被退回的验收任务写成「占位声明不能关闭产品」或「旧候选不能关闭产品」，三维图在验收节点加「关闭受阻」事实，并把验收到产品的连线标成同一原因。同时补上 `PoolObservation.externalHolds` 和未选版本读模型的 `reverse`。`dispatchLedger.test.ts`、`dispatchGraph.test.ts` 与调度目录 9 个文件共 74 项通过，`tsconfig.json` 与 `tsconfig.test.json` 通过。这是脚本对照，不是浏览器重放，也不是实机模型重跑。供应商余额读取接口仍不存在。实机模型加速比未测。内核 D 状态仍不可打断。

- **控制台「在等谁」的状态与关闭原因**：被退回的验收任务在「在等谁」里显示「已退回 · 旧候选不能关闭产品」，任务状态用中文标签而不是原始英文。`DispatchConsole.test.tsx` 14 项通过，`src/frontend/src/app` 152 个文件 1470 项通过，`tsconfig.json`、`tsconfig.test.json` 与 eslint 通过。这是脚本对照，不是浏览器重放，也不是实机模型重跑。供应商余额读取接口仍不存在。实机模型加速比未测。内核 D 状态仍不可打断。

- **第 4 批浏览器重放扩展：关闭受阻的反例**：`dispatch-ledger.spec.ts` 在独立 QA 之前插入两段反例。第一段领取 `accept-product` 后提交旧候选 `sha256(1)`，操作者裁决带上 `reviewed_candidate_sha256=sha256(2)`，后端返回 `applied=false` / `version_mismatch`，任务进入 `rejected`；账本「未进入这四列」和「在等谁」都出现「旧候选不能关闭产品」。第二段提交 `evidence=declaration` 的占位声明，后端返回 `insufficient_evidence`，两处都出现「占位声明不能关闭产品」。两段各自 `reopen` 后任务回到「等待领取」，再走正常 `accept-1` 验收。隔离栈只占用 `18121/18122/18123/18124`，未占用保留端口，未注册实例。`playwright.dispatch.config.ts` 跑该 spec，`1 passed (28.9s)`。计划 `batch4-plan-1795944848440`（`77888402…`）产品结果 `accepted`，独立 QA `verified` / `engineering_run`，会话 `35417f46…`，复核事件序号 54。证据在 `~/.polaris/audits/dispatch-batch4-blocked-20261129/evidence-batch4-blocked.json`。这是脚本化提供商上的浏览器反例，不是实机模型重跑；它把「关闭受阻」从脚本对照升级为真实浏览器证据。供应商余额读取接口仍不存在。实机模型加速比未测。内核 D 状态仍不可打断。已运行的后端进程还没有重载这份代码。

- **复测修补与剩余缺口**：第 4 批浏览器扩展重放已经把「关闭受阻」升级为真实浏览器证据（见上一条）。复测时发现两处测试与未提交代码脱节：`test_engineering_work_plan.py` 的 `_submitted_acceptance_view` 缺 `pool_id`，`test_engineering_autonomous_verification.py` 的 `test_isolated_qa_frame_restores_the_director_deadline` 缺 `append_event` 打桩；两者已按当前代码补齐，`test_engineering_work_plan.py` 48 项、`test_engineering_autonomous_verification.py` 41 项通过。`test_engineering_parallel_benefit.py` 是竞态：并行臂两个分支同时 `submit_worker_candidate`，`acquire_workspace` 是非阻塞 flock，碰撞时抛 `WorkspaceBusyError`；三次重跑一次失败（12.1s）两次通过（40.4s / 41.9s）。生产路径 `POST .../submit-worker-candidate` → `adopt_worker_candidate` → `submit_worker_candidate` 同样会撞到该锁，而 `WorkspaceBusyError` 是既定 fail-closed 信号（见 `engineering_service.py` 的 `admission_blocked`）。该竞态未修，保持为已知缺口；不改为阻塞锁，避免影响既有 fail-closed 语义。供应商余额读取接口仍不存在。实机模型加速比未测。内核 D 状态仍不可打断。
