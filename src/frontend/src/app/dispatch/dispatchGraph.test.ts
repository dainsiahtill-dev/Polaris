import { describe, expect, it } from 'vitest';
import { buildDispatchGraph, oneHop, type DispatchSceneName } from './dispatchGraph';
import { parseWorkPlanView, WORK_PLAN_PROMPTS } from './workPlan';

const version = 'a'.repeat(64);
const candidate = 'b'.repeat(64);
const definition = (id: string, kind: string, depends_on: string[], status: string) => ({
  id,
  kind,
  package: 'delivery',
  deliverable: id + ' output',
  depends_on,
  status,
  waiting_on: status === 'blocked' ? depends_on : [],
  holder: null,
  attempt_id: null,
  candidate_sha256: null,
});
export const recordedPlan = {
  workspace: '/test/project',
  published: true,
  plan_sha256: version,
  request_key: 'published-1',
  project: 'Test project',
  revision: 5,
  catalog_revision: 1,
  plans: [{ request_key: 'published-1', plan_sha256: version, project: 'Test project' }],
  claimable: [],
  waiting: [],
  acceptance: { owner: 'qa', task_id: 'review', status: 'blocked', criteria: [] },
  questions: [
    {
      id: 'remaining_work',
      prompt: WORK_PLAN_PROMPTS[0],
      answer: {
        goal: 'Round trip',
        materials: [],
        completion_criteria: [],
        open_tasks: [],
        open_questions: [],
      },
    },
    { id: 'ready_today', prompt: WORK_PLAN_PROMPTS[1], answer: {} },
    {
      id: 'marginal_agent',
      prompt: WORK_PLAN_PROMPTS[2],
      answer: { mode: 'wait', useful: false, task_ids: [], earlier_delivery: '等待已领取任务' },
    },
  ],
  tasks: [
    definition('input', 'research', [], 'accepted'),
    {
      ...definition('build', 'implementation', ['input'], 'submitted'),
      candidate_sha256: candidate,
      holder: 'builder',
      attempt_id: 'try-one',
    },
    definition('review', 'acceptance', ['build'], 'blocked'),
  ],
  attempts: [
    {
      attempt_id: 'try-one',
      task_id: 'build',
      agent_id: 'builder',
      pool_id: 'shared',
      status: 'submitted',
      created_at: 11,
      updated_at: 14,
      candidate_sha256: candidate,
      transitions: [
        { kind: 'claimed', status: 'claimed', at: 11 },
        { kind: 'submitted', status: 'submitted', at: 14 },
      ],
    },
  ],
  capacity: {
    subscription_limit: null,
    platform_limit: null,
    reserved: 0,
    occupied: null,
    dispatchable: null,
    unknown: [],
    pools: [
      {
        pool_id: 'shared',
        reserved: 0,
        unknown_holds: 0,
        observed_at: 11,
        offered_slots: 2,
        effective_limit_at_claim: 2,
      },
    ],
  },
};

describe('dispatch scene projections', () => {
  it('keeps accepted prerequisites and all directed dependencies in the published version', () => {
    const view = parseWorkPlanView(recordedPlan);
    const graph = buildDispatchGraph(view, 'plan');
    expect(graph.nodes.map((n) => n.id)).toEqual(
      expect.arrayContaining(['task:input', 'task:build', 'task:review']),
    );
    expect(graph.edges.filter((e) => e.kind === 'dependency').map((e) => [e.source, e.target])).toEqual([
      ['task:input', 'task:build'],
      ['task:build', 'task:review'],
    ]);
    const near = oneHop(graph, 'task:input');
    expect(near.nodes.some((n) => n.id === 'task:review')).toBe(false);
  });

  it('draws a host upper bound when dispatchable capacity is still unknown', () => {
    const view = parseWorkPlanView({
      ...recordedPlan,
      capacity: {
        ...recordedPlan.capacity,
        scope: 'host_shared_pool',
        platform_limit: 4,
        local_upper_bound: 3,
        dispatchable: null,
        unknown: [{ field: 'dispatchable', source: '账户余量未披露，不能确认可派数' }],
        pools: [
          {
            pool_id: 'shared',
            limit: 4,
            reserved: 1,
            occupied: 0,
            unknown_holds: 0,
            local_upper_bound: 3,
            dispatchable: null,
            observed_at: 11,
          },
        ],
      },
    });
    const pool = buildDispatchGraph(view, 'capacity').nodes.find((node) => node.id === 'pool:shared');
    expect(pool?.slots).toEqual({ limit: 4, available: 3, kind: 'upper_bound' });
    expect(pool?.facts).toEqual(expect.arrayContaining([['本地上界', '3'], ['当前可派', '未知']]));
  });

  it('names the uncovered pool when another pool already has confirmed slots', () => {
    const view = parseWorkPlanView({
      ...recordedPlan,
      capacity: {
        ...recordedPlan.capacity,
        scope: 'host_shared_pool',
        platform_limit: 5,
        local_upper_bound: 5,
        dispatchable: null,
        unknown: [{ field: 'dispatchable', source: '账户余量未覆盖全部资源池，不能确认可派数' }],
        pools: [
          {
            pool_id: 'beta',
            limit: 3,
            reserved: 0,
            occupied: 0,
            unknown_holds: 0,
            local_upper_bound: 3,
            dispatchable: null,
            dispatchable_source: '账户余量未覆盖该资源池，不能确认该池可派数',
            observed_at: 11,
          },
        ],
      },
    });
    const pool = buildDispatchGraph(view, 'capacity').nodes.find((node) => node.id === 'pool:beta');
    expect(pool?.facts).toEqual(
      expect.arrayContaining([['可派来源', '账户余量未覆盖该资源池，不能确认该池可派数']]),
    );
  });

  it('draws a confirmed dispatchable count without treating the host bound as the account remainder', () => {
    const view = parseWorkPlanView({
      ...recordedPlan,
      capacity: {
        ...recordedPlan.capacity,
        scope: 'host_shared_pool',
        subscription_limit: 8,
        platform_limit: 6,
        reserved: 1,
        occupied: 2,
        local_upper_bound: 3,
        dispatchable: 3,
        unknown: [],
        pools: [
          {
            pool_id: 'shared',
            limit: 6,
            reserved: 1,
            occupied: 2,
            unknown_holds: 0,
            local_upper_bound: 3,
            dispatchable: 3,
            observed_at: 11,
          },
        ],
      },
    });
    const pool = buildDispatchGraph(view, 'capacity').nodes.find((node) => node.id === 'pool:shared');
    expect(pool?.slots).toEqual({ limit: 6, available: 3, kind: 'dispatchable' });
    expect(pool?.facts).toEqual(expect.arrayContaining([['本地上界', '3'], ['当前可派', '3']]));
  });

  it('keeps a disabled pool at zero new slots and names the host policy', () => {
    const view = parseWorkPlanView({
      ...recordedPlan,
      capacity: {
        ...recordedPlan.capacity,
        scope: 'host_shared_pool',
        platform_limit: 2,
        reserved: 0,
        occupied: 1,
        local_upper_bound: 1,
        dispatchable: 0,
        unknown: [],
        pools: [
          {
            pool_id: 'retired',
            limit: 2,
            reserved: 0,
            occupied: 1,
            unknown_holds: 0,
            local_upper_bound: 1,
            dispatchable: 0,
            dispatchable_source: '该资源池已停用，新增可派数为 0',
            disabled: true,
            observed_at: 11,
          },
        ],
      },
    });
    const pool = buildDispatchGraph(view, 'capacity').nodes.find((node) => node.id === 'pool:retired');
    expect(pool?.slots).toEqual({ limit: 2, available: 0, kind: 'dispatchable' });
    expect(pool?.facts).toEqual(
      expect.arrayContaining([
        ['当前可派', '0'],
        ['已占用', '1'],
        ['状态', '停用'],
        ['可派来源', '该资源池已停用，新增可派数为 0'],
      ]),
    );
    expect(pool?.facts.some((fact) => fact[1].includes('解除'))).toBe(false);
  });

  it('names a disabled model hold and links it to the capacity reading', () => {
    const view = parseWorkPlanView({
      ...recordedPlan,
      capacity: {
        ...recordedPlan.capacity,
        scope: 'host_shared_pool',
        scope_id: 'ab'.repeat(16),
        revision: 5,
        observation_mode: 'runtime.v2',
        unknown: [],
        pools: [],
        subjects: [
          {
            kind: 'model',
            id: 'acme/slow',
            dispatchable: 0,
            dispatchable_source: '该模型已停用，新增可派数为 0',
            disabled: true,
            source: 'host:model',
          },
        ],
      },
    });
    const graph = buildDispatchGraph(view, 'capacity');
    const node = graph.nodes.find((item) => item.id === 'constraint:model%3Aacme%2Fslow');
    expect(node?.facts).toEqual(
      expect.arrayContaining([
        ['当前可派', '0'],
        ['状态', '停用'],
        ['可派来源', '该模型已停用，新增可派数为 0'],
      ]),
    );
    expect(node?.facts.some((fact) => fact[1].includes('解除'))).toBe(false);
    expect(graph.edges).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ target: 'constraint:model%3Aacme%2Fslow', kind: 'quota' }),
      ]),
    );
  });

  it('relates execution, candidate, shared pool and observed transitions without inventing a run identity', () => {
    const view = parseWorkPlanView(recordedPlan);
    const overview = buildDispatchGraph(view, 'overview');
    expect(overview.edges).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ source: 'agent:builder', target: 'attempt:try-one' }),
        expect.objectContaining({ source: 'attempt:try-one', target: 'pool:shared' }),
        expect.objectContaining({ source: 'attempt:try-one', target: 'candidate:' + candidate }),
      ]),
    );
    expect(overview.nodes.find((n) => n.id === 'agent:builder')?.run).toBeUndefined();
    const capacity = buildDispatchGraph(view, 'capacity');
    expect(capacity.nodes.find((n) => n.id === 'pool:shared')?.facts).toContainEqual(['当前可派', '未知']);
    const events = buildDispatchGraph(view, 'events');
    expect(events.nodes.filter((n) => n.kind === 'event')).toHaveLength(2);
  });

  it('renders missing data as an empty graph and rejects invalid datasets', () => {
    for (const name of ['overview', 'task', 'plan', 'capacity', 'agents', 'events'] as DispatchSceneName[]) {
      expect(buildDispatchGraph(null, name).nodes).toHaveLength(0);
    }
    expect(() =>
      parseWorkPlanView({ ...recordedPlan, tasks: [recordedPlan.tasks[0], recordedPlan.tasks[0]] }),
    ).toThrow();
    expect(() => parseWorkPlanView({ ...recordedPlan, tasks: 'broken' })).toThrow();
  });

  it('focuses one task with both directions of dependency and its own observed worker', () => {
    const raw = {
      ...recordedPlan,
      tasks: [...recordedPlan.tasks, definition('unrelated', 'research', [], 'ready')],
      attempts: [
        {
          ...recordedPlan.attempts[0],
          run: { instance: 'child-1', workspace: '/work/child', run_id: 'run-64' },
          candidate_artifacts: ['workspace:answer.txt'],
          capacity_scope: 'host_shared_pool',
          lease_state: 'released',
        },
      ],
    };
    const graph = buildDispatchGraph(parseWorkPlanView(raw), 'task', [], { task: 'build' });
    expect(graph.nodes.map((n) => n.id)).toEqual(
      expect.arrayContaining(['task:input', 'task:build', 'task:review']),
    );
    expect(graph.nodes.some((n) => n.id === 'task:unrelated')).toBe(false);
    expect(graph.nodes.find((n) => n.kind === 'agent')?.run).toEqual({
      workspace: '/work/child',
      instance: 'child-1',
      runId: 'run-64',
      role: 'director',
    });
    expect(graph.nodes.map((n) => n.kind)).toEqual(expect.arrayContaining(['artifact', 'lease']));
    const timeline = buildDispatchGraph(parseWorkPlanView(raw), 'events', [], { attempt: 'try-one' });
    expect(timeline.nodes.filter((n) => n.kind === 'state').map((n) => n.status)).toEqual([
      '未知',
      '已领取',
      '未知',
      '待审核',
    ]);
    expect(timeline.edges.filter((e) => e.label === '变化前')).toHaveLength(2);
    const recorded = parseWorkPlanView({
      ...raw,
      attempts: [
        {
          ...raw.attempts[0],
          transitions: [
            { kind: 'claimed', status: 'claimed', at: 11 },
            { kind: 'submitted', status: 'submitted', from: 'claimed', task_from: 'claimed', task_status: 'submitted', at: 14 },
          ],
        },
      ],
    });
    const replay = buildDispatchGraph(recorded, 'events', [], { attempt: 'try-one' });
    const second = replay.nodes.find((n) => n.kind === 'event' && n.title === 'submitted');
    expect(second?.facts).toEqual(
      expect.arrayContaining([
        ['变化前', '已领取'],
        ['变化后', '待审核'],
      ]),
    );
    const prior = replay.edges.find((e) => e.label === '变化前' && e.target === second?.id);
    expect(replay.nodes.find((n) => n.id === prior?.source)?.title).toBe('已领取');
    expect(replay.nodes.find((n) => n.id === replay.edges.find((e) => e.label === '任务变化前' && e.target === second?.id)?.source)?.title).toBe(
      '已领取',
    );
    expect(replay.nodes.find((n) => n.id === replay.edges.find((e) => e.label === '任务变化后' && e.source === second?.id)?.target)?.title).toBe(
      '待审核',
    );
    expect(replay.nodes.find((n) => n.id === replay.edges.find((e) => e.label === '变化后' && e.source === second?.id)?.target)?.title).toBe(
      '待审核',
    );
  });

  it('does not turn operator approval or an older verdict with no provenance into independent product acceptance', () => {
    const acceptance = { ...recordedPlan.acceptance, status: 'accepted', candidate_sha256: candidate };
    const operator = parseWorkPlanView({
      ...recordedPlan,
      acceptance: {
        ...acceptance,
        independent_qa: {
          status: 'unverified',
          source: 'operator',
          session_id: null,
          review_event_seq: null,
          candidate_sha256: null,
          reason: 'no_independent_review',
        },
      },
      plan_outcome: 'accepted',
      product_outcome: 'unverified',
    });
    expect(operator.planOutcome).toBe('accepted');
    expect(operator.productOutcome).toBe('unverified');
    expect(
      parseWorkPlanView({ ...recordedPlan, acceptance, product_outcome: 'accepted' }).productOutcome,
    ).toBe('unverified');
  });

  it('labels the product link with the close-block reason when acceptance is rejected', () => {
    const view = parseWorkPlanView({
      ...recordedPlan,
      tasks: recordedPlan.tasks.map((task) =>
        task.id === 'review'
          ? { ...task, status: 'rejected', failure: { reason: 'version_mismatch' } }
          : task,
      ),
      acceptance: { ...recordedPlan.acceptance, status: 'rejected' },
      product_outcome: 'not_accepted',
    });
    const graph = buildDispatchGraph(view, 'overview');
    const review = graph.nodes.find((node) => node.kind === 'review');
    const product = graph.nodes.find((node) => node.kind === 'project');
    expect(review?.facts).toEqual(expect.arrayContaining([['关闭受阻', '旧候选不能关闭产品']]));
    expect(graph.edges.find((edge) => edge.source === review?.id && edge.target === product?.id)?.label).toBe(
      '旧候选不能关闭产品',
    );
  });

  it('draws a confirmed start pair and does not draw one while the count is unknown', () => {
    const withStarts = (starts: Record<string, unknown>) =>
      parseWorkPlanView({ ...recordedPlan, starts });
    const confirmed = buildDispatchGraph(
      withStarts({
        confirmed: 1,
        local_upper_bound: 1,
        pairs: [{ task_id: 'build', worker_instance: 'alpha', pool_id: 'shared' }],
        unmatched: [{ task_id: 'review', reason: '还在等依赖' }],
        idle_workers: 1,
        unknown: [],
        budget: '任务没有数值预算字段，配对不按预算裁剪',
      }),
      'overview',
    );
    expect(confirmed.edges).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          source: 'task:build',
          target: 'agent:' + encodeURIComponent('start/alpha'),
          kind: 'execution',
          label: '确认开工',
        }),
      ]),
    );
    expect(confirmed.nodes.find((node) => node.id === 'task:review')?.facts).toEqual(
      expect.arrayContaining([['未开工', '还在等依赖']]),
    );
    const unknown = buildDispatchGraph(
      withStarts({
        confirmed: null,
        local_upper_bound: 2,
        pairs: [{ task_id: 'build', worker_instance: 'alpha', pool_id: 'shared' }],
        unmatched: [],
        idle_workers: 1,
        unknown: [{ field: 'confirmed', source: '账户余量未披露，不能确认可开工数' }],
        budget: '任务没有数值预算字段，配对不按预算裁剪',
      }),
      'capacity',
    );
    expect(unknown.edges.some((edge) => edge.label === '确认开工')).toBe(false);
    expect(unknown.nodes.find((node) => node.kind === 'capacity')?.facts).toEqual(
      expect.arrayContaining([
        ['确认开工', '未知'],
        ['开工来源', '账户余量未披露，不能确认可开工数'],
      ]),
    );
  });

  it('links tasks to claim, review and closed lanes and names who submitted', () => {
    const view = parseWorkPlanView({
      ...recordedPlan,
      tasks: [...recordedPlan.tasks, definition('open', 'implementation', [], 'ready')],
    });
    const graph = buildDispatchGraph(view, 'overview');
    expect(graph.edges).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ source: 'task:open', target: 'state:claimable', label: '等待领取' }),
        expect.objectContaining({ source: 'task:build', target: 'state:review-lane', label: '等待审核' }),
        expect.objectContaining({ source: 'agent:builder', target: 'task:build', label: '提交待审' }),
        expect.objectContaining({ source: 'task:input', target: 'state:closed', label: '已经闭合' }),
      ]),
    );
  });

  it('links a confirmed pool remainder to idle compute from the reading source', () => {
    const view = parseWorkPlanView({
      ...recordedPlan,
      capacity: {
        ...recordedPlan.capacity,
        scope: 'host_shared_pool',
        dispatchable: 3,
        pools: [
          {
            pool_id: 'shared',
            source: 'host:lab',
            limit: 6,
            reserved: 0,
            occupied: 1,
            unknown_holds: 0,
            local_upper_bound: 5,
            dispatchable: 3,
            dispatchable_source: 'host:subscription-reading',
            observed_at: 11,
          },
        ],
      },
    });
    const graph = buildDispatchGraph(view, 'overview');
    const edge = graph.edges.find((item) => item.label === '闲置可派');
    expect(edge?.source).toBe('pool:shared');
    expect(graph.nodes.find((node) => node.id === edge?.target)?.facts).toEqual(
      expect.arrayContaining([['可派来源', 'host:subscription-reading']]),
    );
  });

  it('keeps an unconfirmed shared remainder visible as unknown idle compute', () => {
    const view = parseWorkPlanView({
      ...recordedPlan,
      capacity: {
        ...recordedPlan.capacity,
        scope: 'host_shared_pool',
        dispatchable: null,
        pools: [
          {
            pool_id: 'shared',
            source: 'host:lab',
            limit: 6,
            reserved: 0,
            occupied: 1,
            unknown_holds: 0,
            local_upper_bound: 5,
            dispatchable: null,
            dispatchable_source: '账户余量未披露，不能确认可派数',
            observed_at: 11,
          },
        ],
      },
    });
    const graph = buildDispatchGraph(view, 'overview');
    const edge = graph.edges.find((item) => item.label === '闲置可派未知');
    expect(edge?.source).toBe('pool:shared');
    expect(graph.nodes.find((node) => node.id === edge?.target)?.status).toBe('未知');
    expect(graph.edges.some((item) => item.label === '闲置可派')).toBe(false);
  });

  it('links a conflicting attempt to its retained known version', () => {
    const retained = 'ab'.repeat(32);
    const view = parseWorkPlanView({
      ...recordedPlan,
      attempts: [{
        ...recordedPlan.attempts[0],
        conflict_path: 'shared.txt',
        retained_version: retained,
        rejected_version: 'cd'.repeat(32),
      }],
    });
    const graph = buildDispatchGraph(view, 'overview');
    expect(graph.nodes.find((node) => node.kind === 'attempt')?.facts).toEqual(
      expect.arrayContaining([['不兼容路径', 'shared.txt'], ['可选用版本', retained]]),
    );
    expect(graph.edges.some((edge) => edge.label === '可选用已知版本')).toBe(true);
  });
});
