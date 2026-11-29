import type { CapacityReading, QuotaUnknown, StartReading } from './quota';

/** Read model for one published project plan. The server owns the answers. */

export const WORK_PLAN_PROMPTS = [
  '整个产品还要做什么？',
  '哪些工作今天就能同时开工？',
  '再增加一个 Agent，能让客户更早拿到什么？',
] as const;

export interface ReverseBinding {
  reference: string;
  inputDomain: string;
  comparison: string;
  tolerance: string;
  counterexamples: string[];
}

export interface WorkTask {
  id: string;
  deliverable: string;
  kind: string;
  package: string;
}

export interface WaitingTask {
  id: string;
  status: string;
  waitingOn: string[];
  holder: string | null;
  attemptId: string | null;
  candidateSha256: string | null;
  failureReason?: string | null;
}

export interface PublishedTask extends WorkTask, WaitingTask {
  dependsOn: string[];
}

export interface DispatchTransition {
  kind: string;
  status: string;
  at: number;
  from: string | null;
  taskStatus: string | null;
  taskFrom: string | null;
  recheckedTasks: string[];
}

export interface WorkAttempt {
  id: string;
  taskId: string;
  agentId: string;
  poolId: string;
  status: string;
  candidate: string | null;
  artifacts: string[];
  capacityScope: string | null;
  leaseState: string | null;
  verdictSource: string | null;
  conflictPath: string | null;
  retainedVersion: string | null;
  rejectedVersion: string | null;
  workerState: string | null;
  runStatus: string | null;
  run?: { instance: string; workspace: string; runId: string; role: 'director' };
  transitions: DispatchTransition[];
  consumedUpstream: { id: string; status: string; candidate: string | null }[] | null;
}

export interface CompletionCriterion {
  id: string;
  statement: string;
}

export interface PlanVersion {
  planSha256: string;
  requestKey: string;
  project: string;
}

export interface WorkQuestion {
  id: string;
  prompt: string;
  answer: Record<string, unknown>;
}

export interface WorkPlanView {
  workspace: string | null;
  revision: number | null;
  catalogRevision: number | null;
  tasks: PublishedTask[];
  attempts: WorkAttempt[];
  planning: {
    source: 'pm_ce' | 'unattested';
    roles: { role: string; provider: string | null; model: string | null; snapshot: string | null }[];
  };
  published: boolean;
  planSha256: string | null;
  requestKey: string | null;
  project: string | null;
  claimable: WorkTask[];
  waiting: WaitingTask[];
  acceptanceOwner: 'qa' | null;
  acceptanceTaskId: string | null;
  acceptanceStatus: string | null;
  acceptanceCandidate: string | null;
  independentQA: {
    status: 'unverified' | 'verified' | 'stale';
    source: 'operator' | 'unknown' | 'engineering_run';
    sessionId: string | null;
    candidate: string | null;
    reviewSeq: number | null;
  } | null;
  criteria: CompletionCriterion[];
  productOutcome: 'accepted' | 'not_accepted' | 'unverified' | null;
  planOutcome: 'accepted' | 'not_accepted' | null;
  goal: string | null;
  materials: string[];
  reverse: ReverseBinding | null;
  openTasks: WorkTask[];
  openQuestions: { id: string; question: string }[];
  marginalMode: string;
  marginalUseful: boolean;
  marginalTaskIds: string[];
  earlierDelivery: string;
  plans: PlanVersion[] | null;
  notice: string | null;
  capacity: CapacityReading | null;
  starts: StartReading | null;
}

function record(value: unknown, label: string): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error(`${label}不可用`);
  return value as Record<string, unknown>;
}

function text(value: unknown, label: string): string {
  if (typeof value !== 'string' || !value.trim()) throw new Error(`${label}不可用`);
  return value;
}

function optionalText(value: unknown): string | null {
  if (value == null) return null;
  if (typeof value !== 'string') throw new Error('计划字段不可用');
  return value;
}

function task(value: unknown): WorkTask {
  const row = record(value, '任务');
  return {
    id: text(row.id, '任务编号'),
    deliverable: text(row.deliverable, '交付物'),
    kind: text(row.kind, '任务类型'),
    package: typeof row.package === 'string' ? row.package : '',
  };
}

function parseWorkerRun(value: unknown): WorkAttempt['run'] {
  if (!value || typeof value !== 'object') return undefined;
  const row = value as Record<string, unknown>;
  const { instance, workspace, run_id: runId } = row;
  if (
    typeof instance !== 'string' ||
    !instance.trim() ||
    typeof workspace !== 'string' ||
    !workspace.trim() ||
    typeof runId !== 'string' ||
    !runId.trim()
  )
    return undefined;
  return { instance, workspace, runId, role: 'director' };
}

export function parseWorkPlanView(payload: unknown): WorkPlanView {
  const body = record(payload, '计划');
  if (typeof body.published !== 'boolean') throw new Error('计划发布状态不可用');
  const questions = body.questions;
  if (!Array.isArray(questions) || questions.length !== 3) throw new Error('计划没有回答三个问题');
  const parsedQuestions: WorkQuestion[] = questions.map((item, index) => {
    const question = record(item, '问题');
    const prompt = text(question.prompt, '问题');
    if (prompt !== WORK_PLAN_PROMPTS[index]) throw new Error('计划问题与当前读模型不一致');
    return { id: text(question.id, '问题编号'), prompt, answer: record(question.answer, '回答') };
  });
  const claimableRaw = body.claimable;
  if (!Array.isArray(claimableRaw)) throw new Error('可领取任务不可用');
  const waitingRaw = body.waiting;
  if (!Array.isArray(waitingRaw)) throw new Error('等待关系不可用');
  const marginal = parsedQuestions[2].answer;
  const remaining = parsedQuestions[0].answer;
  const plans = parsePlans(body.plans);
  const acceptance = body.acceptance == null ? null : record(body.acceptance, '验收');
  if (body.published && typeof body.plan_sha256 === 'string') {
    if (!acceptance || acceptance.owner !== 'qa') throw new Error('验收负责人不可用');
  }
  const outcome = body.product_outcome;
  if (outcome != null && outcome !== 'accepted' && outcome !== 'not_accepted' && outcome !== 'unverified')
    throw new Error('产品结果不可用');
  const planOutcome = body.plan_outcome;
  if (planOutcome != null && planOutcome !== 'accepted' && planOutcome !== 'not_accepted')
    throw new Error('计划结果不可用');
  const qa = parseIndependentQA(acceptance?.independent_qa);
  const verified =
    qa?.status === 'verified' &&
    qa.source === 'engineering_run' &&
    !!qa.sessionId &&
    qa.reviewSeq !== null &&
    !!qa.candidate &&
    qa.candidate === acceptance?.candidate_sha256;
  const criteriaRaw = Array.isArray(remaining.completion_criteria)
    ? remaining.completion_criteria
    : acceptance && Array.isArray(acceptance.criteria)
      ? acceptance.criteria
      : [];
  const capacity = parseCapacity(body.capacity);
  const planning = body.planning == null ? null : record(body.planning, '规划来源');
  const physical =
    planning?.source === 'pm_ce' &&
    typeof body.plan_sha256 === 'string' &&
    planning.plan_sha256 === body.plan_sha256 &&
    Array.isArray(planning.roles)
      ? planning.roles.map((value: unknown) => {
          const evidence = record(value, '角色来源'),
            snapshot = optionalText(evidence.context_snapshot_ref);
          return {
            role: text(evidence.role, '角色身份'),
            provider: optionalText(evidence.provider_id),
            model: optionalText(evidence.model),
            snapshot: snapshot && /^[0-9a-f]{24}$/.test(snapshot) ? snapshot : null,
          };
        })
      : [];
  return {
    workspace: optionalText(body.workspace),
    revision: count(body.revision),
    catalogRevision: count(body.catalog_revision),
    tasks: uniqueRows(body.tasks, (item) => {
      const row = record(item, '计划任务');
      return { ...task(row), ...parseWaiting(row), dependsOn: stringList(row.depends_on) };
    }),
    attempts: uniqueRows(body.attempts, (item) => {
      const row = record(item, '执行尝试');
      if (!Array.isArray(row.transitions)) throw new Error('尝试记录不可用');
      const worker = row.worker == null ? null : record(row.worker, '执行实例');
      return {
        id: text(row.attempt_id, '尝试身份'),
        taskId: text(row.task_id, '所属任务'),
        agentId: text(row.agent_id, '执行者'),
        poolId: text(row.pool_id, '配额池'),
        status: text(row.status, '尝试状态'),
        candidate: optionalText(row.candidate_sha256),
        artifacts: row.candidate_artifacts == null ? [] : stringList(row.candidate_artifacts),
        capacityScope: optionalText(row.capacity_scope),
        leaseState: optionalText(row.lease_state),
        verdictSource: optionalText(row.verdict_source),
        conflictPath: optionalText(row.conflict_path),
        retainedVersion: optionalText(row.retained_version),
        rejectedVersion: optionalText(row.rejected_version),
        run: parseWorkerRun(row.run),
        workerState: optionalText(worker?.state),
        runStatus: optionalText(worker?.run_status),
        consumedUpstream: consumedUpstream(row.consumed_upstream),
        transitions: row.transitions.map((change) => {
          const event = record(change, '状态变更');
          const prior = Object.prototype.hasOwnProperty.call(event, 'from') ? optionalText(event.from) : null;
          const taskStatus = Object.prototype.hasOwnProperty.call(event, 'task_status')
            ? optionalText(event.task_status)
            : null;
          const taskFrom = Object.prototype.hasOwnProperty.call(event, 'task_from')
            ? optionalText(event.task_from)
            : null;
          return {
            kind: text(event.kind, '变更类型'),
            status: text(event.status, '变更状态'),
            at: timestamp(event.at),
            from: prior && prior.length ? prior : null,
            taskStatus: taskStatus && taskStatus.length ? taskStatus : null,
            taskFrom: taskFrom && taskFrom.length ? taskFrom : null,
            recheckedTasks: Object.prototype.hasOwnProperty.call(event, 'rechecked_tasks')
              ? stringList(event.rechecked_tasks)
              : [],
          };
        }),
      };
    }),
    planning: {
      source:
        physical.some((r) => r.role === 'pm') && physical.some((r) => r.role === 'chief_engineer')
          ? 'pm_ce'
          : 'unattested',
      roles: physical,
    },
    published: body.published,
    planSha256: optionalText(body.plan_sha256),
    requestKey: optionalText(body.request_key),
    project: optionalText(body.project),
    claimable: claimableRaw.map(task),
    waiting: waitingRaw.map(parseWaiting),
    acceptanceOwner: acceptance ? 'qa' : null,
    acceptanceTaskId: acceptance ? optionalText(acceptance.task_id) : null,
    acceptanceStatus: acceptance ? optionalText(acceptance.status) : null,
    acceptanceCandidate: acceptance ? optionalText(acceptance.candidate_sha256) : null,
    criteria: criteriaRaw.map(parseCriterion),
    independentQA: qa,
    planOutcome: planOutcome ?? null,
    productOutcome: outcome === 'accepted' && !verified ? 'unverified' : (outcome ?? null),
    goal: typeof remaining.goal === 'string' ? remaining.goal : null,
    materials: stringList(remaining.materials),
    reverse: parseReverse(body.pm),
    openTasks: Array.isArray(remaining.open_tasks) ? remaining.open_tasks.map(task) : [],
    openQuestions: Array.isArray(remaining.open_questions)
      ? remaining.open_questions.map(parseOpenQuestion)
      : [],
    marginalMode: text(marginal.mode, '新增 Agent 判断'),
    marginalUseful: marginal.useful === true,
    marginalTaskIds: stringList(marginal.task_ids),
    earlierDelivery: text(marginal.earlier_delivery, '提前交付'),
    plans,
    notice:
      typeof remaining.notice === 'string'
        ? remaining.notice
        : typeof marginal.earlier_delivery === 'string' && marginal.mode === 'select'
          ? marginal.earlier_delivery
          : null,
    capacity,
    starts: parseStarts(body.starts),
  };
}



function parseReverse(value: unknown): ReverseBinding | null {
  if (value == null) return null;
  const pm = record(value, '立项');
  if (pm.kind == null || pm.kind === 'forward') return null;
  if (pm.kind !== 'reverse') throw new Error('项目类型不可用');
  const reference = text(pm.reference, '逆向只读参照');
  const inputDomain = text(pm.input_domain, '逆向输入域');
  const comparison = text(pm.comparison, '逆向比较方法');
  const tolerance = text(pm.tolerance, '逆向容差');
  const examples = pm.counterexamples;
  if (!Array.isArray(examples) || examples.length === 0)
    throw new Error('逆向反例不可用');
  return {
    reference,
    inputDomain,
    comparison,
    tolerance,
    counterexamples: examples.map((item) => text(item, '逆向反例')),
  };
}

function consumedUpstream(value: unknown): { id: string; status: string; candidate: string | null }[] | null {
  if (value == null) return null;
  if (!Array.isArray(value)) throw new Error('上游结论不可用');
  return value.map((item) => {
    const row = record(item, '上游结论');
    return {
      id: text(row.id, '上游任务'),
      status: text(row.status, '上游状态'),
      candidate: optionalText(row.candidate_sha256),
    };
  });
}

function uniqueRows<T extends { id: string }>(value: unknown, parse: (row: unknown) => T): T[] {
  if (value == null) return [];
  if (!Array.isArray(value)) throw new Error('调度记录不可用');
  const rows = value.map(parse);
  if (new Set(rows.map((row) => row.id)).size !== rows.length) throw new Error('调度记录身份重复');
  return rows;
}

function timestamp(value: unknown): number {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0 || value > 8640000000000)
    throw new Error('观测时间不可用');
  return value;
}

function parseIndependentQA(value: unknown): WorkPlanView['independentQA'] {
  if (value == null) return null;
  const row = record(value, '独立验收'),
    status = row.status,
    source = row.source;
  if (status !== 'unverified' && status !== 'verified' && status !== 'stale')
    throw new Error('独立验收状态不可用');
  if (source !== 'operator' && source !== 'unknown' && source !== 'engineering_run')
    throw new Error('独立验收来源不可用');
  return {
    status,
    source,
    sessionId: optionalText(row.session_id),
    candidate: optionalText(row.candidate_sha256),
    reviewSeq: count(row.review_event_seq),
  };
}


export function parseStarts(value: unknown): StartReading | null {
  if (value == null) return null;
  const body = record(value, '开工');
  return {
    confirmed: count(body.confirmed),
    localUpperBound: count(body.local_upper_bound),
    pairs: parseStartPairs(body.pairs),
    unmatched: parseUnmatched(body.unmatched),
    idleWorkers: count(body.idle_workers),
    unknown: parseStartUnknown(body.unknown),
    budget: optionalText(body.budget),
  };
}

function parseStartUnknown(value: unknown): QuotaUnknown[] {
  if (value == null) return [];
  if (!Array.isArray(value)) throw new Error('开工来源不可用');
  return value.map((item) => {
    const row = record(item, '开工来源');
    return { field: text(row.field, '开工字段'), source: text(row.source, '开工来源') };
  });
}

function parseStartPairs(value: unknown): StartReading['pairs'] {
  if (value == null) return [];
  if (!Array.isArray(value)) throw new Error('开工配对不可用');
  return value.map((item) => {
    const row = record(item, '开工配对');
    return {
      taskId: text(row.task_id, '开工任务'),
      workerInstance: text(row.worker_instance, '开工执行者'),
      poolId: text(row.pool_id, '开工配额池'),
    };
  });
}

function parseUnmatched(value: unknown): StartReading['unmatched'] {
  if (value == null) return [];
  if (!Array.isArray(value)) throw new Error('未开工原因不可用');
  return value.map((item) => {
    const row = record(item, '未开工原因');
    return { taskId: text(row.task_id, '未开工任务'), reason: text(row.reason, '未开工原因') };
  });
}

export function parseCapacity(value: unknown): CapacityReading | null {
  if (value == null) return null;
  const body = record(value, '名额');
  const unknownRaw = body.unknown;
  if (!Array.isArray(unknownRaw)) throw new Error('名额来源不可用');
  const unknown: QuotaUnknown[] = unknownRaw.map((item) => {
    const row = record(item, '名额来源');
    return { field: text(row.field, '名额字段'), source: text(row.source, '名额来源') };
  });
  return {
    scope: body.scope === 'host_shared_pool' ? 'host_shared_pool' : 'workspace_operator',
    scopeId: optionalText(body.scope_id),
    revision: count(body.revision),
    observationMode: body.observation_mode === 'runtime.v2' ? 'runtime.v2' : 'snapshot',
    observedAt: body.observed_at == null ? null : timestamp(body.observed_at),
    pools: uniqueRows(body.pools, (item) => {
      const row = record(item, '配额池');
      return {
        id: text(row.pool_id, '配额池'),
        reserved: count(row.reserved),
        unknownHolds: count(row.unknown_holds),
        observedAt: row.observed_at == null ? null : timestamp(row.observed_at),
        offered: count(row.offered_slots),
        limitAtClaim: count(row.effective_limit_at_claim),
        remainderAtClaim: count(row.subscription_remainder_at_claim),
        limit: count(row.limit),
        subscriptionLimit: count(row.subscription_limit),
        occupied: count(row.occupied),
        localUpperBound: count(row.local_upper_bound),
        dispatchable: count(row.dispatchable),
        dispatchableSource: optionalText(row.dispatchable_source),
        source: optionalText(row.source),
        rateLimited: row.rate_limited === true,
        disabled: row.disabled === true,
        externalHolds: count(row.external_holds),
      };
    }),
    subjects: uniqueRows(body.subjects, (item) => {
      const row = record(item, '模型或角色约束');
      const kind = row.kind;
      if (kind !== 'model' && kind !== 'role') throw new Error('模型或角色约束不可用');
      return {
        id: text(row.id, '模型或角色'),
        kind,
        dispatchable: count(row.dispatchable),
        dispatchableSource: optionalText(row.dispatchable_source),
        source: optionalText(row.source),
        rateLimited: row.rate_limited === true,
        disabled: row.disabled === true,
      };
    }),
    subscriptionLimit: count(body.subscription_limit),
    platformLimit: count(body.platform_limit),
    reserved: count(body.reserved),
    occupied: count(body.occupied),
    localUpperBound: count(body.local_upper_bound),
    dispatchable: count(body.dispatchable),
    externalHolds: count(body.external_holds),
    unknown,
  };
}

function count(value: unknown): number | null {
  if (value == null) return null;
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 0) throw new Error('名额不可用');
  return value;
}

function parseWaiting(value: unknown): WaitingTask {
  const row = record(value, '等待任务');
  return {
    id: text(row.id, '任务编号'),
    status: text(row.status, '任务状态'),
    waitingOn: stringList(row.waiting_on),
    holder: optionalText(row.holder),
    attemptId: optionalText(row.attempt_id),
    candidateSha256: optionalText(row.candidate_sha256),
    failureReason: parseFailure(row.failure),
  };
}

function parseFailure(value: unknown): string | null {
  if (value == null) return null;
  const row = record(value, '任务失败记录');
  const reason = optionalText(row.reason);
  if (reason) return reason;
  if (row.rejected === true) return 'rejected';
  if (row.falsified != null) return 'falsified';
  if (row.recheck != null) return 'recheck';
  if (row.located_task_ids != null) return 'located';
  return null;
}

function parseCriterion(value: unknown): CompletionCriterion {
  const row = record(value, '完成标准');
  return { id: text(row.id, '完成标准'), statement: text(row.statement, '完成标准') };
}

function parseOpenQuestion(value: unknown): { id: string; question: string } {
  const row = record(value, '研究问题');
  return { id: text(row.id, '研究问题'), question: text(row.question, '研究问题') };
}

function parsePlans(value: unknown): PlanVersion[] | null {
  if (value == null) return null;
  if (!Array.isArray(value)) throw new Error('计划版本不可用');
  return value.map((item) => {
    const row = record(item, '计划版本');
    return {
      planSha256: text(row.plan_sha256, '计划版本'),
      requestKey: text(row.request_key, '计划版本'),
      project: text(row.project, '项目'),
    };
  });
}

function stringList(value: unknown): string[] {
  if (!Array.isArray(value) || value.some((item) => typeof item !== 'string'))
    throw new Error('计划列表不可用');
  return value as string[];
}
