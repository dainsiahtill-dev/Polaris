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
      '已领取',
      '待审核',
    ]);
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
});
