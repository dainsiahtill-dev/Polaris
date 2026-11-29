import type { WorkPlanView, PublishedTask } from './workPlan';

export const SCENES = {
  overview: '项目总览',
  task: '任务关系',
  plan: '计划依赖',
  capacity: '共享算力',
  agents: 'Agent',
  events: '状态回放',
} as const;
export type DispatchSceneName = keyof typeof SCENES;
export const FAMILIES = {
  plan: ['计划归属', '#86bce9'],
  dependency: ['任务依赖', '#69edbb'],
  execution: ['Agent 执行', '#5ac9ff'],
  quota: ['算力占用', '#bc9df4'],
  review: ['候选与验收', '#ffca8a'],
  change: ['状态变化', '#f49bbb'],
} as const;
export type RelationKind = keyof typeof FAMILIES;
export type ObjectKind =
  | 'project'
  | 'goal'
  | 'plan'
  | 'package'
  | 'task'
  | 'agent'
  | 'attempt'
  | 'pool'
  | 'constraint'
  | 'candidate'
  | 'review'
  | 'event'
  | 'capacity'
  | 'state'
  | 'lease'
  | 'artifact';
export interface DispatchIdentity {
  instance: string;
  workspace: string;
  runId: string;
  role?: 'pm' | 'chief_engineer' | 'director' | 'qa';
}
export interface DispatchAgent {
  id: string;
  taskId: string | null;
  run?: DispatchIdentity;
}
export interface GraphNode {
  id: string;
  kind: ObjectKind;
  title: string;
  status: string;
  facts: [string, string][];
  run?: DispatchIdentity;
  slots?: { limit: number; available: number; kind: 'dispatchable' | 'upper_bound' };
  observedAt?: number;
}
export interface GraphEdge {
  id: string;
  source: string;
  target: string;
  kind: RelationKind;
  label: string;
}
export interface DispatchGraph {
  nodes: GraphNode[];
  edges: GraphEdge[];
}

const STATUS: Record<string, string> = {
  ready: '待领取',
  blocked: '等依赖',
  claimed: '已领取',
  running: '执行中',
  submitted: '待审核',
  in_review: '待审核',
  accepted: '已闭合',
  rejected: '已退回',
  returned: '返工待领',
  recheck: '待复核',
  falsified: '假设已证伪',
  unknown: '待核对',
  release_unknown: '释放待核对',
  cancelled: '已取消',
  failed: '失败',
  interrupted: '已中断',
  resolved: '已解决',
  reserved: '已预留',
  occupied: '占用中',
  released: '已释放',
};
export const statusLabel = (status: string) => STATUS[status] ?? status;
export function runningAttempts(view: WorkPlanView | null) {
  return new Set(
    (view?.attempts ?? [])
      .filter((a) => a.run && a.workerState === 'running' && a.runStatus === 'running')
      .map((a) => a.id),
  );
}
export function taskDisplayStatus(task: PublishedTask, running: ReadonlySet<string>): string {
  return task.status === 'claimed' && task.attemptId && running.has(task.attemptId)
    ? '执行中'
    : statusLabel(task.status);
}
const CLOSE_BLOCK_LABELS: Record<string, string> = {
  insufficient_evidence: '占位声明不能关闭产品',
  version_mismatch: '旧候选不能关闭产品',
  stale_upstream: '上游版本已变，不能关闭',
  rejected: '已退回，尚未重开',
  located: '集成失败已定位',
  falsified: '假设已证伪',
  recheck: '上游换版待复核',
};
export function closeBlockDetail(
  task: Pick<PublishedTask, 'status' | 'failureReason'> | undefined,
): string | null {
  if (!task || task.status !== 'rejected') return null;
  if (!task.failureReason) return '已退回，尚未重开';
  return CLOSE_BLOCK_LABELS[task.failureReason] ?? task.failureReason;
}
const idOf = (kind: ObjectKind, id: string) => kind + ':' + encodeURIComponent(id);
function stateLane(display: string): {
  key: string;
  title: string;
  relation: RelationKind;
  label: string;
  actor?: string;
} | null {
  if (display === '待领取' || display === '返工待领') {
    return { key: 'claimable', title: '待领取', relation: 'execution', label: '等待领取' };
  }
  if (display === '执行中' || display === '已领取') {
    return { key: 'executing', title: '执行中', relation: 'execution', label: '正在执行', actor: '正在执行' };
  }
  if (display === '待审核') {
    return { key: 'review-lane', title: '待审核', relation: 'review', label: '等待审核', actor: '提交待审' };
  }
  if (display === '已闭合') {
    return { key: 'closed', title: '已闭合', relation: 'review', label: '已经闭合' };
  }
  return null;
}
const numberOrUnknown = (v: number | null | undefined) => (v == null ? '未知' : String(v));

/** Older snapshots only identified open work and unmet dependencies. Preserve that scope. */
function availableTasks(v: WorkPlanView): PublishedTask[] {
  if (v.tasks.length) return v.tasks;
  const definitions = new Map([...v.openTasks, ...v.claimable].map((t) => [t.id, t]));
  const states = new Map(v.waiting.map((t) => [t.id, t]));
  const ready = new Set(v.claimable.map((t) => t.id));
  return [...new Set([...definitions.keys(), ...states.keys()])].map((id) => {
    const t = definitions.get(id),
      s = states.get(id);
    return {
      id,
      deliverable: t?.deliverable ?? id,
      package: t?.package ?? '',
      kind: t?.kind ?? '',
      status: s?.status ?? (ready.has(id) ? 'ready' : '未知'),
      dependsOn: s?.waitingOn ?? [],
      waitingOn: s?.waitingOn ?? [],
      holder: s?.holder ?? null,
      attemptId: s?.attemptId ?? null,
      candidateSha256: s?.candidateSha256 ?? null,
    };
  });
}

/** One read model, addressed objects and typed links. Unknowns never create a worker, acceptance or quota. */
export function buildDispatchGraph(
  view: WorkPlanView | null,
  scene: DispatchSceneName,
  agents: readonly DispatchAgent[] = [],
  focus: { task?: string; attempt?: string } = {},
): DispatchGraph {
  const nodes = new Map<string, GraphNode>();
  const edges = new Map<string, GraphEdge>();
  function node(
    kind: ObjectKind,
    key: string,
    title: string,
    status: string,
    facts: GraphNode['facts'] = [],
  ) {
    const id = idOf(kind, key);
    if (!nodes.has(id)) nodes.set(id, { id, kind, title, status, facts });
    return nodes.get(id)!;
  }
  function link(source: string, target: string, kind: RelationKind, label: string) {
    if (!nodes.has(source) || !nodes.has(target)) return;
    const id = JSON.stringify([source, kind, label, target]);
    edges.set(id, { id, source, target, kind, label });
  }
  const result = (): DispatchGraph => ({ nodes: [...nodes.values()], edges: [...edges.values()] });
  const scoped = view?.published && !!view.planSha256;
  const showAgents = scene === 'agents' || scene === 'overview' || scene === 'task';
  if (showAgents) {
    for (const a of agents) {
      if (scene === 'task' && focus.task && a.taskId !== focus.task) continue;
      const item = node('agent', a.id, a.id, '工程运行', a.taskId ? [['任务', a.taskId]] : []);
      if (a.run?.instance && a.run.workspace && a.run.runId) item.run = a.run;
    }
  }
  if (!view || (!scoped && (scene !== 'capacity' || !view.capacity))) return result();
  const catalog = availableTasks(view);
  const running = runningAttempts(view);
  const selectedTask = scene === 'task' ? catalog.find((t) => t.id === focus.task) : undefined;
  const tasks = selectedTask
    ? catalog.filter(
        (t) =>
          t.id === selectedTask.id ||
          selectedTask.dependsOn.includes(t.id) ||
          t.dependsOn.includes(selectedTask.id),
      )
    : catalog;
  const planScene = ['overview', 'plan', 'task'].includes(scene);
  if (planScene) {
    const p = node(
      'project',
      view.project ?? view.planSha256!,
      view.project || '当前项目',
      view.productOutcome === 'accepted' ? '产品已接受' : '待整体验收',
    );
    const authored = view.planning.source === 'pm_ce';
    const plan = node('plan', view.planSha256!, authored ? 'CE 项目计划' : '项目计划', '已发布', [
      ['版本', view.planSha256!],
      ['发布请求', view.requestKey ?? '未知'],
      ['规划来源', authored ? 'PM / CE 实际调用' : '未核验角色来源'],
    ]);
    if (view.goal) {
      const goal = node('goal', view.planSha256!, authored ? 'PM 目标文档' : '客户目标', '已发布', [
        ['客户目标', view.goal],
        ...view.materials.map((m, i): [string, string] => ['材料 ' + (i + 1), m]),
        ...view.criteria.map((c): [string, string] => [c.id, c.statement]),
      ]);
      link(p.id, goal.id, 'plan', '客户目标');
      link(goal.id, plan.id, 'plan', '据此分解');
      if (authored && scene !== 'plan')
        for (const r of view.planning.roles) {
          const author = node(
            'agent',
            'planning/' + r.role + '/' + view.planSha256,
            r.role === 'pm' ? 'PM' : 'Chief Engineer',
            '已返回规划材料',
            [
              ['提供商', r.provider ?? '未知'],
              ['模型', r.model ?? '未知'],
              ['请求快照', r.snapshot ?? '未知'],
            ],
          );
          link(
            author.id,
            r.role === 'pm' ? goal.id : plan.id,
            'plan',
            r.role === 'pm' ? '整理目标' : '分解任务',
          );
        }
    } else link(p.id, plan.id, 'plan', '采用计划');
    for (const t of tasks) {
      const item = node('task', t.id, t.deliverable, taskDisplayStatus(t, running), [
        ['任务', t.id],
        ['工作包', t.package || '未知'],
        ['类型', t.kind || '未知'],
        ['领取人', t.holder ?? '尚无记录'],
        ['等待前置', t.waitingOn.join('、') || '无'],
        ...(t.candidateSha256 ? [['候选', t.candidateSha256] as [string, string]] : []),
      ]);
      if (t.package) {
        const pack = node('package', t.package, t.package, '工作包');
        link(plan.id, pack.id, 'plan', '包含工作包');
        link(pack.id, item.id, 'plan', '包含任务');
      } else link(plan.id, item.id, 'plan', '收录任务');
    }
    for (const t of tasks)
      for (const dep of t.dependsOn) {
        if (selectedTask && t.id !== selectedTask.id && dep !== selectedTask.id) continue;
        const prereq = node('task', dep, dep, '状态未知');
        link(prereq.id, idOf('task', t.id), 'dependency', '前置任务');
      }
    if (view.acceptanceTaskId && (!selectedTask || selectedTask.id === view.acceptanceTaskId)) {
      const closeBlock = closeBlockDetail(tasks.find((t) => t.id === view.acceptanceTaskId));
      const review = node(
        'review',
        view.acceptanceTaskId,
        '产品验收',
        view.productOutcome === 'accepted'
          ? '独立验收通过'
          : view.independentQA?.status === 'stale'
            ? '候选需复核'
            : '独立验收未证',
        [
          ['负责人', view.acceptanceOwner || '未知'],
          ['计划任务', statusLabel(view.acceptanceStatus || '未知')],
          ['裁决来源', view.independentQA?.source || '未知'],
          ...(closeBlock ? [['关闭受阻', closeBlock] as [string, string]] : []),
          ...view.criteria.map((c) => [c.id, c.statement] as [string, string]),
        ],
      );
      link(idOf('task', view.acceptanceTaskId), review.id, 'review', '承担整体验收');
      for (const a of agents) {
        if (a.run?.role === 'qa' && a.run.runId === view.independentQA?.sessionId)
          link(idOf('agent', a.id), review.id, 'review', '独立审阅');
      }
      if (view.acceptanceCandidate) {
        const c = node('candidate', view.acceptanceCandidate, '集成候选', '已记录', [
          ['版本', view.acceptanceCandidate],
        ]);
        link(c.id, review.id, 'review', '受审版本');
      }
      link(
        review.id,
        p.id,
        'review',
        view.productOutcome === 'accepted' ? '交付已接受' : (closeBlock ?? '交付判定'),
      );
    }
  }
  if (scene === 'overview' || scene === 'task') {
    for (const t of tasks) {
      const lane = stateLane(taskDisplayStatus(t, running));
      if (!lane) continue;
      const state = node('state', lane.key, lane.title, lane.title, [['任务状态', lane.title]]);
      link(idOf('task', t.id), state.id, lane.relation, lane.label);
    }
  }
  if (scene === 'plan') return result();
  const showPools = ['capacity', 'overview', 'task'].includes(scene);
  const pools = view.capacity?.pools ?? [];
  if (showPools)
    for (const p of pools) {
      if (selectedTask && !view.attempts.some((a) => a.taskId === selectedTask.id && a.poolId === p.id))
        continue;
      const shared = view.capacity?.scope === 'host_shared_pool';
      const pool = node('pool', p.id, p.id, shared ? '宿主共享池' : '计划领取记录', [
        ['来源', p.source ?? '计划尝试'],
        [shared ? '共享池预留' : '本计划预留', numberOrUnknown(p.reserved)],
        ['已占用', numberOrUnknown(p.occupied)],
        ['待核对占用', numberOrUnknown(p.unknownHolds)],
        ['宿主上限', numberOrUnknown(p.limit)],
        ['账户上限', numberOrUnknown(p.subscriptionLimit)],
        ['上次领取的上限', numberOrUnknown(p.limitAtClaim)],
        ['当时订阅余量', numberOrUnknown(p.remainderAtClaim)],
        ['本地上界', numberOrUnknown(p.localUpperBound)],
        ['当前可派', numberOrUnknown(shared ? p.dispatchable : null)],
        ...(shared ? [['其他实例占用', numberOrUnknown(p.externalHolds)] as [string, string]] : []),
        ...(p.disabled
          ? [['状态', '停用'] as [string, string]]
          : p.rateLimited
            ? [['状态', '限流'] as [string, string]]
            : []),
        ...(shared && p.dispatchableSource
          ? [['可派来源', p.dispatchableSource] as [string, string]]
          : []),
      ]);
      if ((scene === 'overview' || scene === 'capacity') && shared) {
        const known = p.dispatchable != null;
        const idle = node(
          'state',
          'idle/' + p.id,
          '闲置可派',
          known ? (p.dispatchable! > 0 ? '有余量' : '没有余量') : '未知',
          [
            ['当前可派', known ? String(p.dispatchable) : '未知'],
            ['可派来源', p.dispatchableSource || (known ? '未知' : '账户余量未确认')],
          ],
        );
        link(
          pool.id,
          idle.id,
          'quota',
          known ? (p.dispatchable! > 0 ? '闲置可派' : '没有可派余量') : '闲置可派未知',
        );
      }
      if (shared && p.limit != null && p.limit > 0) {
        if (p.dispatchable != null && p.dispatchable <= p.limit) {
          pool.slots = { limit: p.limit, available: p.dispatchable, kind: 'dispatchable' };
        } else if (p.localUpperBound != null && p.localUpperBound <= p.limit) {
          pool.slots = { limit: p.limit, available: p.localUpperBound, kind: 'upper_bound' };
        }
      }
    }
  if (scene === 'capacity') {
    const c = view.capacity;
    const summary = node(
      'capacity',
      c?.scopeId ?? view.planSha256 ?? 'workspace',
      c?.scope === 'host_shared_pool' ? '宿主共享名额' : '当前计划名额',
      c?.observationMode === 'runtime.v2' ? '名额观测' : '最近快照',
      [
        ['订阅上限', numberOrUnknown(c?.subscriptionLimit)],
        ['平台上限', numberOrUnknown(c?.platformLimit)],
        ['已预留', numberOrUnknown(c?.reserved)],
        ['已占用', numberOrUnknown(c?.occupied)],
        ['本地上界', numberOrUnknown(c?.localUpperBound)],
        ['当前可派', numberOrUnknown(c?.dispatchable)],
        ['确认开工', numberOrUnknown(view.starts?.confirmed)],
        ['本地开工上界', numberOrUnknown(view.starts?.localUpperBound)],
        ['空闲执行者', numberOrUnknown(view.starts?.idleWorkers)],
      ],
    );
    const startSource = view.starts?.unknown.find((item) => item.field === 'confirmed')?.source;
    if (view.starts?.confirmed == null && startSource) summary.facts.push(['开工来源', startSource]);
    for (const p of pools) link(summary.id, idOf('pool', p.id), 'quota', '观测范围');
    for (const item of c?.subjects ?? []) {
      const held = node(
        'constraint',
        item.kind + ':' + item.id,
        item.id,
        item.kind === 'model' ? '模型约束' : '角色约束',
        [
          ['当前可派', numberOrUnknown(item.dispatchable)],
          ...(item.disabled ? [['状态', '停用'] as [string, string]] : item.rateLimited ? [['状态', '限流'] as [string, string]] : []),
          ...(item.dispatchableSource ? [['可派来源', item.dispatchableSource] as [string, string]] : []),
          ...(item.source ? [['来源', item.source] as [string, string]] : []),
        ],
      );
      link(summary.id, held.id, 'quota', '新增开工约束');
    }
  }
  const byTask = new Map(tasks.map((t) => [t.id, t]));
  const starts = view.starts;
  if (starts && ['overview', 'capacity', 'task', 'agents'].includes(scene)) {
    for (const item of starts.unmatched) {
      if (selectedTask && item.taskId !== selectedTask.id) continue;
      const existing = nodes.get(idOf('task', item.taskId));
      if (existing && !existing.facts.some((fact) => fact[0] === '未开工'))
        existing.facts.push(['未开工', item.reason]);
    }
    if (starts.confirmed != null) {
      for (const pair of starts.pairs) {
        if (selectedTask && pair.taskId !== selectedTask.id) continue;
        const known = byTask.get(pair.taskId);
        const task = node(
          'task',
          pair.taskId,
          known?.deliverable || pair.taskId,
          known ? taskDisplayStatus(known, running) : '确认可开工',
        );
        const worker = node('agent', 'start/' + pair.workerInstance, pair.workerInstance, '确认可开工', [
          ['配额池', pair.poolId],
          ['任务', pair.taskId],
        ]);
        link(task.id, worker.id, 'execution', '确认开工');
        if (showPools) {
          if (!nodes.has(idOf('pool', pair.poolId))) node('pool', pair.poolId, pair.poolId, '确认名额');
          link(worker.id, idOf('pool', pair.poolId), 'quota', '占用确认名额');
        }
      }
    }
  }
  for (const a of view.attempts) {
    if (
      (selectedTask && a.taskId !== selectedTask.id) ||
      (scene === 'events' && focus.attempt && a.id !== focus.attempt)
    )
      continue;
    const item = node('attempt', a.id, a.id, statusLabel(a.status), [
      ['任务', a.taskId],
      ['执行者', a.agentId],
      ['配额池', a.poolId],
      ['子运行', a.runStatus ? statusLabel(a.runStatus) : '未知'],
      ['裁决来源', a.verdictSource ?? '未知'],
      ...(a.conflictPath ? [['不兼容路径', a.conflictPath] as [string, string]] : []),
      ...(a.retainedVersion ? [['可选用版本', a.retainedVersion] as [string, string]] : []),
      ...(a.consumedUpstream == null
        ? [['上游结论', '领取时未记录'] as [string, string]]
        : a.consumedUpstream.map(
            (item): [string, string] => [
              '上游 ' + item.id,
              statusLabel(item.status) + (item.candidate ? ' · ' + item.candidate.slice(0, 8) : ' · 无候选'),
            ],
          )),
    ]);
    if (scene !== 'events') {
      const agent = node(
        'agent',
        a.run ? 'worker/' + a.id : a.agentId,
        a.agentId,
        a.run ? '已绑定工程运行' : '有尝试记录',
        a.run
          ? [
              ['实例', a.run.instance],
              ['工作区', a.run.workspace],
              ['运行', a.run.runId],
            ]
          : [],
      );
      if (a.run) agent.run = a.run;
      link(agent.id, item.id, 'execution', '承担尝试');
      if (a.retainedVersion && a.conflictPath) {
        link(item.id, idOf('task', a.taskId), 'review', '可选用已知版本');
      }
      if (showPools) {
        const pool = node('pool', a.poolId, a.poolId, '仅有尝试记录', [['当前可派', '未知']]);
        if (a.leaseState && a.capacityScope === 'host_shared_pool') {
          const lease = node('lease', a.id, '名额 · ' + a.agentId, statusLabel(a.leaseState), [
            ['状态', statusLabel(a.leaseState)],
            ['配额池', a.poolId],
          ]);
          link(item.id, lease.id, 'quota', '分配名额');
          link(lease.id, pool.id, 'quota', '来自共享池');
        } else link(item.id, pool.id, 'quota', '使用配额池');
      }
      if (scene !== 'capacity') {
        const t = byTask.get(a.taskId);
        const task = node('task', a.taskId, t?.deliverable || a.taskId, statusLabel(t?.status ?? '未知'));
        link(task.id, item.id, 'execution', '执行尝试');
        if (a.candidate) {
          const cand = node('candidate', a.candidate, '候选 ' + a.candidate.slice(0, 10), '已记录', [
            ['版本', a.candidate],
          ]);
          link(item.id, cand.id, 'review', '提交版本');
          for (const path of a.artifacts) {
            const artifact = node('artifact', JSON.stringify([a.candidate, path]), path, '已记录', [
              ['工件', path],
              ['版本', a.candidate],
            ]);
            link(cand.id, artifact.id, 'review', '包含工件');
          }
        }
      }
    }
    if (scene === 'events') {
      a.transitions.forEach((change, index) => {
        const beforeKnown = Boolean(change.from);
        const beforeLabel = beforeKnown ? statusLabel(change.from!) : '变化前未记录';
        const afterLabel = statusLabel(change.status);
        const before = node(
          'state',
          JSON.stringify([a.id, index, 'before']),
          beforeLabel,
          beforeKnown ? beforeLabel : '未知',
          [
            ['尝试', a.id],
            ['变化前', beforeKnown ? beforeLabel : '未记录'],
          ],
        );
        const ev = node('event', JSON.stringify([a.id, index]), change.kind, afterLabel, [
          ['观测时间', new Date(change.at * 1000).toISOString()],
          ['尝试', a.id],
          ['任务', a.taskId],
          ['变化前', beforeKnown ? beforeLabel : '未记录'],
          ['变化后', afterLabel],
        ]);
        ev.observedAt = change.at;
        const after = node('state', JSON.stringify([a.id, index, 'after']), afterLabel, afterLabel, [
          ['尝试', a.id],
          ['变化后', afterLabel],
        ]);
        link(before.id, ev.id, 'change', '变化前');
        link(ev.id, after.id, 'change', '变化后');
        link(item.id, ev.id, 'change', '记录变化');
        if (change.taskStatus) {
          const taskBeforeKnown = Boolean(change.taskFrom);
          const taskBeforeLabel = taskBeforeKnown ? statusLabel(change.taskFrom!) : '任务变化前未记录';
          const taskAfterLabel = statusLabel(change.taskStatus);
          const taskBefore = node(
            'state',
            JSON.stringify([a.id, index, 'task-before']),
            taskBeforeLabel,
            taskBeforeKnown ? taskBeforeLabel : '未知',
            [
              ['任务', a.taskId],
              ['变化前', taskBeforeKnown ? taskBeforeLabel : '未记录'],
            ],
          );
          const taskAfter = node(
            'state',
            JSON.stringify([a.id, index, 'task-after']),
            taskAfterLabel,
            taskAfterLabel,
            [
              ['任务', a.taskId],
              ['变化后', taskAfterLabel],
            ],
          );
          link(taskBefore.id, ev.id, 'change', '任务变化前');
          link(ev.id, taskAfter.id, 'change', '任务变化后');
          ev.facts.push(
            ['任务变化前', taskBeforeKnown ? taskBeforeLabel : '未记录'],
            ['任务变化后', taskAfterLabel],
          );
        }
        for (const taskId of change.recheckedTasks) {
          const marked = node('task', taskId, taskId, '待复核', [
            ['任务', taskId],
            ['变化后', '待复核'],
          ]);
          link(ev.id, marked.id, 'change', '标为待复核');
        }
      });
    }
  }
  if (scene === 'overview' || scene === 'task') {
    for (const t of tasks) {
      const lane = stateLane(taskDisplayStatus(t, running));
      if (!lane?.actor || !t.holder || !t.attemptId) continue;
      const attempt = view.attempts.find((item) => item.id === t.attemptId);
      const actor = nodes.get(idOf('agent', attempt?.run ? 'worker/' + attempt.id : t.holder));
      if (actor) link(actor.id, idOf('task', t.id), 'execution', lane.actor);
    }
  }
  return result();
}

export function oneHop(graph: DispatchGraph, id: string): DispatchGraph {
  const edge = graph.edges.find((e) => e.id === id);
  const anchors = new Set(edge ? [edge.source, edge.target] : [id]);
  const edges = graph.edges.filter((e) => anchors.has(e.source) || anchors.has(e.target));
  const included = new Set([...anchors, ...edges.flatMap((e) => [e.source, e.target])]);
  return { nodes: graph.nodes.filter((n) => included.has(n.id)), edges };
}
