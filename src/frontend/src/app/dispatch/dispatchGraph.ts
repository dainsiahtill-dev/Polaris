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
  slots?: { limit: number; available: number };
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
const idOf = (kind: ObjectKind, id: string) => kind + ':' + encodeURIComponent(id);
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
      link(review.id, p.id, 'review', view.productOutcome === 'accepted' ? '交付已接受' : '交付判定');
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
        ['上次领取的上限', numberOrUnknown(p.limitAtClaim)],
        ['当时订阅余量', numberOrUnknown(p.remainderAtClaim)],
        ['当前可派', numberOrUnknown(shared ? p.dispatchable : null)],
      ]);
      if (shared && p.limit != null && p.limit > 0 && p.dispatchable != null && p.dispatchable <= p.limit) {
        pool.slots = { limit: p.limit, available: p.dispatchable };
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
        ['当前可派', numberOrUnknown(c?.dispatchable)],
      ],
    );
    for (const p of pools) link(summary.id, idOf('pool', p.id), 'quota', '观测范围');
  }
  const byTask = new Map(tasks.map((t) => [t.id, t]));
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
      let previous = item.id;
      a.transitions.forEach((change, index) => {
        const ev = node('event', JSON.stringify([a.id, index]), change.kind, statusLabel(change.status), [
          ['观测时间', new Date(change.at * 1000).toISOString()],
          ['尝试', a.id],
          ['任务', a.taskId],
          ['状态', statusLabel(change.status)],
        ]);
        ev.observedAt = change.at;
        link(previous, ev.id, 'change', index ? '下一次观测' : '记录变化');
        const state = node(
          'state',
          JSON.stringify([a.id, index]),
          statusLabel(change.status),
          statusLabel(change.status),
          [['尝试', a.id]],
        );
        link(ev.id, state.id, 'change', '到达状态');
        previous = state.id;
      });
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
