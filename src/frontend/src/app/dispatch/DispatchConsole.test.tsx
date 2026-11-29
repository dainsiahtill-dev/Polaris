import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { getWorkPlan } from '@/services/engineeringRunService';
import { DispatchConsole } from './DispatchConsole';
import { parseWorkPlanView } from './workPlan';

vi.mock('@/services/engineeringRunService', () => ({ getWorkPlan: vi.fn() }));
const transport = vi.hoisted(() => ({
  subscribeChannels: vi.fn(() => () => undefined),
  registerMessageHandler: vi.fn(() => () => undefined),
}));
vi.mock('@/runtime/transport', () => ({
  useConnectionState: () => ({ connected: false, reconnecting: false, error: null }),
  useTransportActions: () => transport,
  useMessageHandler: () => transport,
}));

const unpublished = {
  published: false,
  plan_sha256: null,
  request_key: null,
  project: null,
  claimable: [],
  waiting: [],
  acceptance: null,
  questions: [
    {
      id: 'remaining_work',
      prompt: '整个产品还要做什么？',
      answer: { goal: null, materials: [], completion_criteria: [], open_tasks: [], open_questions: [] },
    },
    { id: 'ready_today', prompt: '哪些工作今天就能同时开工？', answer: { claimable: [], waiting: [] } },
    {
      id: 'marginal_agent',
      prompt: '再增加一个 Agent，能让客户更早拿到什么？',
      answer: { useful: false, mode: 'unpublished', task_ids: [], earlier_delivery: '还没有已发布的计划' },
    },
  ],
};

const published = {
  published: true,
  plan_sha256: 'ab'.repeat(32),
  request_key: 'plan-1',
  project: 'spore-creator',
  pm: {
    goal: '同一只生物可以编辑',
    materials: ['骨架'],
    completion_criteria: [{ id: 'edit', statement: '能编辑' }],
  },
  claimable: [
    {
      id: 'skeleton-ik',
      package: 'creator',
      kind: 'research',
      deliverable: '骨骼与 IK 结论',
      inputs: [],
      outputs: ['pose'],
      depends_on: [],
      write_boundary: 'skeleton-ik',
      exclusive_resources: [],
    },
  ],
  waiting: [
    {
      id: 'integrate-creator',
      status: 'blocked',
      waiting_on: ['joint-pose'],
      holder: null,
      attempt_id: null,
      candidate_sha256: null,
      failure: null,
    },
  ],
  acceptance: {
    owner: 'qa',
    task_id: 'accept-product',
    status: 'blocked',
    candidate_sha256: null,
    criteria: [{ id: 'edit', statement: '能编辑' }],
  },
  product_outcome: 'not_accepted',
  questions: [
    {
      id: 'remaining_work',
      prompt: '整个产品还要做什么？',
      answer: {
        goal: '同一只生物可以编辑',
        materials: ['骨架'],
        completion_criteria: [{ id: 'edit', statement: '能编辑' }],
        open_tasks: [{ id: 'integrate-creator', deliverable: '同一版创造器', kind: 'integration' }],
        open_questions: [{ id: 'skeleton-ik', question: '骨骼如何驱动？' }],
      },
    },
    { id: 'ready_today', prompt: '哪些工作今天就能同时开工？', answer: { claimable: [], waiting: [] } },
    {
      id: 'marginal_agent',
      prompt: '再增加一个 Agent，能让客户更早拿到什么？',
      answer: {
        useful: true,
        mode: 'independent',
        task_ids: ['skeleton-ik'],
        earlier_delivery: '还可同时领取：骨骼与 IK 结论',
      },
    },
  ],
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('parseWorkPlanView', () => {
  it('rejects a payload that does not answer the three questions', () => {
    expect(() => parseWorkPlanView({ published: true })).toThrow(/三个问题/);
  });
  it('reads claimable work from the published version', () => {
    const view = parseWorkPlanView(published);
    expect(view.planSha256).toBe('ab'.repeat(32));
    expect(view.claimable.map((item) => item.id)).toEqual(['skeleton-ik']);
    expect(view.waiting[0]?.waitingOn).toEqual(['joint-pose']);
    expect(view.acceptanceOwner).toBe('qa');
    expect(view.productOutcome).toBe('not_accepted');
    expect(view.earlierDelivery).toContain('骨骼与 IK');
    expect(view.reverse).toBeNull();
    expect(view.starts).toBeNull();
  });
  it('reads an optional start projection without requiring the field', () => {
    const view = parseWorkPlanView({
      ...published,
      starts: {
        confirmed: 1,
        local_upper_bound: 3,
        pairs: [{ task_id: 'skeleton-ik', worker_instance: 'w1', pool_id: 'pool-a' }],
        unmatched: [{ task_id: 'integrate-creator', reason: '还在等依赖' }],
        idle_workers: 2,
        unknown: [],
        budget: '任务没有数值预算字段，配对不按预算裁剪',
      },
    });
    expect(view.starts).toEqual({
      confirmed: 1,
      localUpperBound: 3,
      pairs: [{ taskId: 'skeleton-ik', workerInstance: 'w1', poolId: 'pool-a' }],
      unmatched: [{ taskId: 'integrate-creator', reason: '还在等依赖' }],
      idleWorkers: 2,
      unknown: [],
      budget: '任务没有数值预算字段，配对不按预算裁剪',
    });
  });
  it('reads the frozen reverse binding and rejects a partial one', () => {
    const view = parseWorkPlanView({
      ...published,
      pm: {
        ...published.pm,
        kind: 'reverse',
        reference: 'frozen-spore-creature-829',
        input_domain: '同一只冻结生物',
        comparison: '与只读参照逐项对照',
        tolerance: 'exact',
        counterexamples: ['保存后重开丢失姿态'],
      },
    });
    expect(view.reverse).toEqual({
      reference: 'frozen-spore-creature-829',
      inputDomain: '同一只冻结生物',
      comparison: '与只读参照逐项对照',
      tolerance: 'exact',
      counterexamples: ['保存后重开丢失姿态'],
    });
    expect(() =>
      parseWorkPlanView({
        ...published,
        pm: {
          ...published.pm,
          kind: 'reverse',
          reference: 'frozen-spore-creature-829',
          input_domain: '同一只冻结生物',
          tolerance: 'exact',
          counterexamples: ['保存后重开丢失姿态'],
        },
      }),
    ).toThrow(/比较方法/);
  });
});

describe('DispatchConsole', () => {
  it('shows an unpublished plan without claim controls', async () => {
    vi.mocked(getWorkPlan).mockResolvedValue({ ok: true, data: unpublished });
    const open = vi.fn();
    render(<DispatchConsole workspace="/workspace/scoped" onOpenEngineering={open} />);
    expect(await screen.findByRole('heading', { name: '等待 CE 发布全量计划' })).toBeInTheDocument();
    expect(screen.getByText('整个产品还要做什么？')).toBeInTheDocument();
    expect(screen.getByText('哪些工作今天就能同时开工？')).toBeInTheDocument();
    expect(screen.getByText('再增加一个 Agent，能让客户更早拿到什么？')).toBeInTheDocument();
    expect(screen.getByText('名额观测未接入')).toBeInTheDocument();
    expect(screen.getByText('实时推送未连接')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '领取' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '打开工程控制台' }));
    expect(open).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole('button', { name: '重新读取' }));
    await waitFor(() => expect(getWorkPlan).toHaveBeenCalledTimes(2));
  });

  it('shows the published version, who waits, and who accepts', async () => {
    vi.mocked(getWorkPlan).mockResolvedValue({ ok: true, data: published });
    render(<DispatchConsole workspace="/workspace/scoped" onOpenEngineering={vi.fn()} />);
    expect(await screen.findByText('skeleton-ik · 骨骼与 IK 结论')).toBeInTheDocument();
    expect(screen.getByText(/integrate-creator · 等依赖 · 等待 joint-pose/)).toBeInTheDocument();
    expect(screen.getByText(/负责人 qa/)).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '等待领取' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '执行中' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '等待审核' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '已闭合' })).toBeInTheDocument();
    expect(screen.getByText('还可同时领取：骨骼与 IK 结论')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '提交' })).not.toBeInTheDocument();
  });

  it('names the close-block reason on a rejected acceptance task in the waiting list', async () => {
    vi.mocked(getWorkPlan).mockResolvedValue({
      ok: true,
      data: {
        ...published,
        waiting: [
          ...published.waiting,
          {
            id: 'accept-product',
            status: 'rejected',
            waiting_on: ['merge'],
            holder: null,
            attempt_id: null,
            candidate_sha256: null,
            failure: { reason: 'version_mismatch' },
          },
        ],
      },
    });
    render(<DispatchConsole workspace="/workspace/scoped" onOpenEngineering={vi.fn()} />);
    expect(
      await screen.findByText(/accept-product · 已退回 · 旧候选不能关闭产品 · 等待 merge/),
    ).toBeInTheDocument();
  });

  it('does not list a device wait as work that can start today', async () => {
    vi.mocked(getWorkPlan).mockResolvedValue({
      ok: true,
      data: {
        ...published,
        starts: {
          confirmed: 0,
          local_upper_bound: 3,
          pairs: [],
          unmatched: [{ task_id: 'skeleton-ik', reason: '等待取样设备' }],
          idle_workers: 3,
          unknown: [],
          budget: '任务没有数值预算字段，配对不按预算裁剪',
        },
      },
    });
    render(<DispatchConsole workspace="/workspace/scoped" onOpenEngineering={vi.fn()} />);
    expect(await screen.findByText(/skeleton-ik · 骨骼与 IK 结论 · 等待取样设备/)).toBeInTheDocument();
    expect(screen.getByText('没有可领取的任务。')).toBeInTheDocument();
  });

  it('asks for a plan version instead of merging several plans', async () => {
    const index = {
      ...unpublished,
      published: true,
      plans: [
        { plan_sha256: 'ab'.repeat(32), request_key: 'plan-a', project: 'spore-creator-a' },
        { plan_sha256: 'cd'.repeat(32), request_key: 'plan-b', project: 'spore-creator-b' },
      ],
      questions: [
        {
          id: 'remaining_work',
          prompt: '整个产品还要做什么？',
          answer: {
            goal: null,
            materials: [],
            completion_criteria: [],
            open_tasks: [],
            open_questions: [],
            notice: '有多份已发布计划，请先选定一版',
          },
        },
        {
          id: 'ready_today',
          prompt: '哪些工作今天就能同时开工？',
          answer: { claimable: [], waiting: [], notice: '有多份已发布计划，请先选定一版' },
        },
        {
          id: 'marginal_agent',
          prompt: '再增加一个 Agent，能让客户更早拿到什么？',
          answer: {
            useful: false,
            mode: 'select',
            task_ids: [],
            earlier_delivery: '有多份已发布计划，请先选定一版',
          },
        },
      ],
    };
    vi.mocked(getWorkPlan).mockImplementation(async (_workspace: string, key?: string) => {
      if (key === 'plan-b') {
        return {
          ok: true,
          data: {
            ...published,
            plan_sha256: 'cd'.repeat(32),
            request_key: 'plan-b',
            project: 'spore-creator-b',
          },
        };
      }
      return { ok: true, data: index };
    });
    render(<DispatchConsole workspace="/workspace/scoped" onOpenEngineering={vi.fn()} />);
    expect(await screen.findByRole('heading', { name: '请选择计划版本' })).toBeInTheDocument();
    expect(screen.getByText('未选定')).toBeInTheDocument();
    expect(screen.getByText('没有可领取的任务。')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /spore-creator-b/ }));
    expect(await screen.findByText('skeleton-ik · 骨骼与 IK 结论')).toBeInTheDocument();
    expect(screen.queryByText(/spore-creator-a/)).toBeInTheDocument();
    expect(screen.getByText('可领任务只来自当前这一版。')).toBeInTheDocument();
    expect(getWorkPlan).toHaveBeenLastCalledWith('/workspace/scoped', 'plan-b');
    expect(screen.getByRole('button', { name: /spore-creator-b/, pressed: true })).toBeInTheDocument();
  });

  it('keeps the three prompts and unknown capacity when the read fails', async () => {
    vi.mocked(getWorkPlan).mockResolvedValue({ ok: false, error: 'Not Found' });
    render(<DispatchConsole workspace="/workspace/scoped" onOpenEngineering={vi.fn()} />);
    expect(await screen.findByRole('alert')).toHaveTextContent('Not Found');
    expect(screen.getByText('整个产品还要做什么？')).toBeInTheDocument();
    expect(screen.getByText('哪些工作今天就能同时开工？')).toBeInTheDocument();
    expect(screen.getByText('再增加一个 Agent，能让客户更早拿到什么？')).toBeInTheDocument();
    expect(screen.getByText('可领任务未知。')).toBeInTheDocument();
    expect(screen.getByText('等待关系未知。')).toBeInTheDocument();
    expect(screen.getByText('名额观测未接入')).toBeInTheDocument();
    expect(screen.getByText('实时推送未连接')).toBeInTheDocument();
    expect(screen.getByText('未知')).toBeInTheDocument();
    expect(screen.queryByText('未发布')).not.toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: '等待 CE 发布全量计划' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '领取' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '提交' })).not.toBeInTheDocument();
  });

  it('names unknown quota sources and opens the workbench for the real run', async () => {
    vi.mocked(getWorkPlan).mockResolvedValue({ ok: true, data: unpublished });
    const openAgent = vi.fn();
    render(
      <DispatchConsole
        workspace="/workspace/scoped"
        onOpenEngineering={vi.fn()}
        runId="run-7"
        instanceId="inst-1"
        workers={[
          {
            id: 'director-a',
            taskId: 'import-list',
            run: { instance: 'inst-1', workspace: '/workspace/scoped', runId: 'run-7' },
          },
          { id: 'unbound-worker', taskId: null },
        ]}
        onOpenAgent={openAgent}
      />,
    );
    expect(await screen.findByText(/订阅上限/)).toBeInTheDocument();
    expect(screen.getByText(/平台上限/)).toBeInTheDocument();
    expect(screen.getByText(/已预留/)).toBeInTheDocument();
    expect(screen.getByText(/已占用/)).toBeInTheDocument();
    expect(screen.getByText(/可派名额/)).toBeInTheDocument();
    expect(screen.getAllByText(/来源：/).length).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole('button', { name: '打开 director-a 的工程工作台' }));
    expect(openAgent).toHaveBeenCalledWith({
      instance: 'inst-1',
      workspace: '/workspace/scoped',
      runId: 'run-7',
    });
    expect(screen.getByRole('button', { name: '打开 unbound-worker 的工程工作台' })).toBeDisabled();
  });

  it('lists each provider pool and hides a stale remainder', async () => {
    vi.mocked(getWorkPlan).mockResolvedValue({
      ok: true,
      data: {
        ...published,
        capacity: {
          scope: 'host_shared_pool',
          observation_mode: 'snapshot',
          subscription_limit: null,
          platform_limit: 4,
          reserved: 1,
          occupied: 1,
          dispatchable: 2,
          unknown: [{ field: 'subscription_limit', source: '宿主资源上限不提供订阅账户余额' }],
          pools: [
            {
              pool_id: 'minimax',
              limit: 4,
              occupied: 1,
              reserved: 1,
              local_upper_bound: 2,
              dispatchable: null,
              source: 'host:llm-config',
            },
          ],
        },
      },
    });
    render(<DispatchConsole workspace="/workspace/scoped" onOpenEngineering={vi.fn()} />);
    const line = await screen.findByText(/配置并发 4/);
    expect(line).toHaveTextContent('minimax');
    expect(line).toHaveTextContent('已占用 1');
    expect(line).toHaveTextContent('本地上界 2');
    expect(line).toHaveTextContent('可派 未知');
    expect(line).toHaveTextContent('尚无当前可用的实时观测');
    expect(screen.getByText(/宿主资源上限不提供订阅账户余额/)).toBeInTheDocument();
  });

  it('marks a rate-limited pool without turning its upper bound into dispatchable slots', async () => {
    vi.mocked(getWorkPlan).mockResolvedValue({
      ok: true,
      data: {
        ...published,
        capacity: {
          scope: 'host_shared_pool',
          observation_mode: 'snapshot',
          observed_at: 1700000000,
          subscription_limit: null,
          platform_limit: 3,
          reserved: 1,
          occupied: 0,
          local_upper_bound: 1,
          dispatchable: null,
          unknown: [{ field: 'dispatchable', source: '账户余量未披露，不能确认可派数' }],
          pools: [
            {
              pool_id: 'throttled',
              limit: 2,
              occupied: 0,
              reserved: 0,
              local_upper_bound: 2,
              dispatchable: 0,
              dispatchable_source: '该资源池限流，新增可派数为 0',
              rate_limited: true,
              source: 'host:throttled',
            },
          ],
        },
      },
    });
    render(<DispatchConsole workspace="/workspace/scoped" onOpenEngineering={vi.fn()} />);
    const line = (await screen.findAllByText(/throttled/)).find((node) => node.textContent?.includes('限流'));
    expect(line).toHaveTextContent('限流');
    expect(line).toHaveTextContent('本地上界 2');
    expect(line).toHaveTextContent('可派 未知');
    expect(line).toHaveTextContent('尚无当前可用的实时观测');
    expect(screen.getByText(/最近观测 2023-11-14T22:13:20.000Z/)).toBeInTheDocument();
  });

  it('shows the local start bound and does not keep a confirmed start without live observation', async () => {
    vi.mocked(getWorkPlan).mockResolvedValue({
      ok: true,
      data: {
        ...published,
        starts: {
          confirmed: 1,
          local_upper_bound: 3,
          pairs: [],
          unmatched: [],
          idle_workers: 1,
          unknown: [],
          budget: '任务没有数值预算字段，配对不按预算裁剪',
        },
      },
    });
    render(<DispatchConsole workspace="/workspace/scoped" onOpenEngineering={vi.fn()} />);
    const confirmed = (await screen.findAllByText(/确认开工/)).find((node) => node.tagName === 'LI');
    expect(confirmed).toHaveTextContent('未知');
    expect(confirmed).toHaveTextContent('尚无当前可用的实时观测，不能确认可开工数');
    expect(screen.getByText(/本地开工上界/)).toHaveTextContent('3');
    expect(screen.getByText(/配对不按预算裁剪/)).toBeInTheDocument();
  });
});
