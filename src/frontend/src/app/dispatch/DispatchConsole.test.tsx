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
    expect(screen.getByText(/integrate-creator · blocked · 等待 joint-pose/)).toBeInTheDocument();
    expect(screen.getByText(/负责人 qa/)).toBeInTheDocument();
    expect(screen.getByText('还可同时领取：骨骼与 IK 结论')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '提交' })).not.toBeInTheDocument();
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
});
