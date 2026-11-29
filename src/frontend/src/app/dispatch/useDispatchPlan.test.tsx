import { act, renderHook, waitFor } from '@testing-library/react';
import { gzipSync } from 'node:zlib';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { getWorkPlan } from '@/services/engineeringRunService';
import { buildDispatchLedger } from './dispatchLedger';
import { WORK_PLAN_PROMPTS } from './workPlan';
import { useDispatchPlan } from './useDispatchPlan';

const transport = vi.hoisted(() => {
  let incoming: ((message: unknown) => void) | undefined;
  return {
    subscribeChannels: vi.fn(() => vi.fn()),
    registerMessageHandler: vi.fn((fn: (message: unknown) => void) => {
      incoming = fn;
      return () => {
        incoming = undefined;
      };
    }),
    emit: (message: unknown) => incoming?.(message),
    connected: true,
    reconnecting: false,
  };
});
vi.mock('@/runtime/transport', () => ({
  useConnectionState: () => ({ connected: transport.connected, reconnecting: transport.reconnecting, error: null }),
  useTransportActions: () => transport,
  useMessageHandler: () => transport,
}));
vi.mock('@/services/engineeringRunService', () => ({ getWorkPlan: vi.fn() }));
const hash = 'a'.repeat(64);
const make = (revision: number, workspace = '/active') => ({
  published: true,
  workspace,
  plan_sha256: hash,
  request_key: 'p1',
  project: 'Release',
  revision,
  catalog_revision: 1,
  plans: [{ request_key: 'p1', plan_sha256: hash, project: 'Release' }],
  claimable: [] as Array<Record<string, unknown>>,
  waiting: [] as Array<Record<string, unknown>>,
  acceptance: { owner: 'qa' },
  questions: WORK_PLAN_PROMPTS.map((prompt, i) => ({
    id: String(i),
    prompt,
    answer: {
      materials: [],
      open_questions: [],
      task_ids: [],
      mode: 'ready',
      earlier_delivery: '可并行',
      completion_criteria: [],
      open_tasks: [],
    },
  })),
});
const event = (view: ReturnType<typeof make>, extra: Record<string, unknown> = {}) => ({
  type: 'EVENT',
  protocol: 'runtime.v2',
  event: {
    channel: 'status.work_plan',
    kind: 'work_plan.changed',
    payload: {
      workspace: view.workspace,
      plan_sha256: view.plan_sha256,
      request_key: view.request_key,
      revision: view.revision,
      catalog_revision: view.catalog_revision,
      requires_snapshot: false,
      view,
      ...extra,
    },
  },
});
beforeEach(() => vi.clearAllMocks());
describe('work plan runtime binding', () => {
  it('applies a bounded compressed version and rejects a mismatched expanded identity', async () => {
    vi.mocked(getWorkPlan).mockResolvedValue({ ok: true, data: make(1) });
    const { result } = renderHook(() => useDispatchPlan('/active', 'p1'));
    await waitFor(() => expect(result.current.view?.revision).toBe(1));
    function send(rev: number, workspace = '/active') {
      const raw = Buffer.from(JSON.stringify(make(rev, workspace)), 'utf8');
      act(() =>
        transport.emit(
          event(make(rev), {
            view: undefined,
            view_encoding: 'gzip+base64',
            view_bytes: raw.byteLength,
            encoded_view: gzipSync(raw).toString('base64'),
          }),
        ),
      );
    }
    send(2);
    await waitFor(() => expect(result.current.view?.revision).toBe(2));
    send(3, '/another');
    await waitFor(() => expect(result.current.stale).toBeTruthy());
    expect(result.current.view?.revision).toBe(2);
    expect(getWorkPlan).toHaveBeenCalledTimes(1);
  });
  it('uses published payloads directly, ignoring late snapshots, duplicate revisions, and other workspaces', async () => {
    let resolve!: (arg: { ok: true; data: ReturnType<typeof make> }) => void;
    vi.mocked(getWorkPlan).mockImplementationOnce(
      () =>
        new Promise((r) => {
          resolve = r;
        }),
    );
    const { result, unmount } = renderHook(() => useDispatchPlan('/active'));
    expect(transport.subscribeChannels).toHaveBeenCalledWith([{ channel: 'status.work_plan', tailLines: 0 }]);
    act(() => transport.emit(event(make(3))));
    await waitFor(() => expect(result.current.view?.revision).toBe(3));
    await act(async () => resolve({ ok: true, data: make(1) }));
    act(() => {
      transport.emit(event(make(7, '/other')));
      transport.emit(event(make(2)));
    });
    expect(result.current.view?.revision).toBe(3);
    expect(getWorkPlan).toHaveBeenCalledTimes(1);
    unmount();
    expect(transport.registerMessageHandler.mock.results[0].value).toBeTypeOf('function');
  });
  it('marks an oversized update stale until an authoritative read reaches that revision', async () => {
    vi.mocked(getWorkPlan)
      .mockResolvedValueOnce({ ok: true, data: make(1) })
      .mockResolvedValueOnce({ ok: true, data: make(3) })
      .mockResolvedValueOnce({ ok: true, data: make(4) });
    const { result } = renderHook(() => useDispatchPlan('/active'));
    await waitFor(() => expect(result.current.view?.revision).toBe(1));
    act(() =>
      transport.emit(
        event(make(4), { requires_snapshot: true, reason: 'projection_too_large', view: undefined }),
      ),
    );
    expect(result.current.stale).toBeTruthy();
    expect(getWorkPlan).toHaveBeenCalledTimes(1);
    await act(async () => {
      await result.current.refresh();
    });
    expect(result.current.stale).toBeTruthy();
    await act(async () => {
      await result.current.refresh();
    });
    expect(result.current.stale).toBe('');
    expect(result.current.view?.revision).toBe(4);
  });
  it('updates shared capacity across projects only for the observed host scope, preserving the newer resource revision', async () => {
    const scope = 'c'.repeat(64);
    const capacity = (revision: number, dispatchable: number) => ({
      scope: 'host_shared_pool',
      scope_id: scope,
      revision,
      observation_mode: 'runtime.v2',
      platform_limit: 3,
      reserved: 3 - dispatchable,
      occupied: 0,
      dispatchable,
      unknown: [],
      pools: [],
    });
    vi.mocked(getWorkPlan).mockResolvedValue({ ok: true, data: { ...make(1), capacity: capacity(1, 2) } });
    const { result } = renderHook(() => useDispatchPlan('/active'));
    await waitFor(() => expect(result.current.view?.capacity?.dispatchable).toBe(2));
    const update = (workspace: string, scopeId: string, rev: number) => ({
      type: 'EVENT',
      protocol: 'runtime.v2',
      event: {
        channel: 'status.capacity',
        type: 'capacity.changed',
        payload: { workspace, scope_id: scopeId, revision: rev, capacity: capacity(rev, 0) },
      },
    });
    act(() => {
      transport.emit(update('/other', scope, 8));
      transport.emit(update('/active', 'd'.repeat(64), 9));
    });
    expect(result.current.view?.capacity?.dispatchable).toBe(2);
    act(() => transport.emit(update('/active', scope, 5)));
    await waitFor(() => expect(result.current.view?.capacity?.dispatchable).toBe(0));
    act(() => transport.emit(event({ ...make(2), capacity: capacity(2, 2) } as ReturnType<typeof make>)));
    expect(result.current.view?.revision).toBe(2);
    expect(result.current.view?.capacity?.dispatchable).toBe(0);
    expect(vi.mocked(getWorkPlan)).toHaveBeenCalledTimes(1);
  });

  it('follows one task from claimable to closed and ignores a duplicate or foreign push', async () => {
    const bone = {
      id: 'bone',
      package: 'lab',
      kind: 'research',
      deliverable: '骨骼',
      inputs: [],
      outputs: [],
      depends_on: [],
      write_boundary: 'bone',
      exclusive_resources: [],
    };
    const stage = (revision: number, status: 'ready' | 'claimed' | 'submitted' | 'accepted') => ({
      ...make(revision),
      claimable: status === 'ready' ? [bone] : [],
      waiting:
        status === 'ready'
          ? []
          : [{ id: 'bone', status, waiting_on: [], holder: 'director-a', attempt_id: 'try-1', candidate_sha256: null, failure: null }],
    });
    vi.mocked(getWorkPlan).mockResolvedValue({ ok: true, data: stage(1, 'ready') });
    const { result } = renderHook(() => useDispatchPlan('/active', 'p1'));
    await waitFor(() => expect(buildDispatchLedger(result.current.view)?.claimable.map((item) => item.id)).toEqual(['bone']));
    act(() => transport.emit(event(stage(2, 'claimed'))));
    await waitFor(() => expect(buildDispatchLedger(result.current.view)?.executing[0]?.actor).toBe('director-a'));
    act(() => transport.emit(event(stage(3, 'submitted'))));
    await waitFor(() => expect(buildDispatchLedger(result.current.view)?.review.map((item) => item.id)).toEqual(['bone']));
    act(() => transport.emit(event(stage(4, 'accepted'))));
    await waitFor(() => expect(buildDispatchLedger(result.current.view)?.closed.map((item) => item.id)).toEqual(['bone']));
    const duplicate = stage(4, 'ready');
    const foreign = stage(8, 'ready');
    foreign.workspace = '/other';
    act(() => {
      transport.emit(event(duplicate));
      transport.emit(event(foreign));
    });
    expect(buildDispatchLedger(result.current.view)?.closed.map((item) => item.id)).toEqual(['bone']);
    expect(result.current.view?.revision).toBe(4);
  });
});


describe('dispatch observation boundaries', () => {
  it('keeps a timestamped reading across disconnect and does not recount the same capacity revision', async () => {
    transport.connected = true;
    const scope = 'e'.repeat(64);
    const observed = 1_700_000_000;
    const capacity = {
      scope: 'host_shared_pool',
      scope_id: scope,
      revision: 4,
      observation_mode: 'runtime.v2',
      observed_at: observed,
      platform_limit: 3,
      reserved: 1,
      occupied: 0,
      dispatchable: 2,
      unknown: [],
      pools: [],
    };
    vi.mocked(getWorkPlan).mockResolvedValue({ ok: true, data: { ...make(1), capacity } });
    const { result, rerender } = renderHook(() => useDispatchPlan('/active'));
    await waitFor(() => expect(result.current.view?.capacity?.reserved).toBe(1));
    expect(result.current.view?.capacity?.observedAt).toBe(observed);
    act(() => {
      transport.connected = false;
    });
    rerender();
    expect(result.current.connected).toBe(false);
    expect(result.current.view?.capacity?.observedAt).toBe(observed);
    expect(result.current.view?.capacity?.reserved).toBe(1);
    expect(result.current.view?.capacity?.dispatchable).toBeNull();
    expect(result.current.view?.capacity?.unknown).toEqual([
      { field: 'dispatchable', source: '连接中断，不能确认可派数' },
    ]);
    act(() => {
      transport.connected = true;
      transport.emit({
        type: 'EVENT',
        protocol: 'runtime.v2',
        event: {
          channel: 'status.capacity',
          type: 'capacity.changed',
          payload: { workspace: '/active', scope_id: scope, revision: 4, capacity },
        },
      });
    });
    rerender();
    expect(result.current.view?.capacity?.reserved).toBe(1);
    expect(result.current.view?.capacity?.dispatchable).toBeNull();
    act(() => {
      transport.emit({
        type: 'EVENT',
        protocol: 'runtime.v2',
        event: {
          channel: 'status.capacity',
          type: 'capacity.changed',
          payload: {
            workspace: '/active',
            scope_id: scope,
            revision: 5,
            capacity: { ...capacity, revision: 5, dispatchable: 1, reserved: 2 },
          },
        },
      });
    });
    rerender();
    expect(result.current.view?.capacity?.reserved).toBe(2);
    expect(result.current.view?.capacity?.dispatchable).toBe(1);
    transport.connected = true;
  });

  it('clears a confirmed start count on disconnect and keeps the local start bound', async () => {
    transport.connected = true;
    const starts = {
      confirmed: 2,
      local_upper_bound: 3,
      pairs: [{ task_id: 'paint', worker_instance: 'alpha', pool_id: 'physical' }],
      unmatched: [],
      idle_workers: 2,
      unknown: [],
      budget: '任务没有数值预算字段，配对不按预算裁剪',
    };
    vi.mocked(getWorkPlan).mockResolvedValue({ ok: true, data: { ...make(1), starts } });
    const { result, rerender } = renderHook(() => useDispatchPlan('/active'));
    await waitFor(() => expect(result.current.view?.starts?.confirmed).toBe(2));
    expect(result.current.view?.starts?.localUpperBound).toBe(3);
    act(() => {
      transport.connected = false;
    });
    rerender();
    expect(result.current.view?.starts?.confirmed).toBeNull();
    expect(result.current.view?.starts?.localUpperBound).toBe(3);
    expect(result.current.view?.starts?.unknown).toEqual([
      { field: 'confirmed', source: '连接中断，不能确认可开工数' },
    ]);
    transport.connected = true;
  });

  it('does not keep the previous project after the workspace changes', async () => {
    transport.connected = true;
    vi.mocked(getWorkPlan).mockImplementation(async (workspace: string) => ({
      ok: true,
      data: { ...make(1, workspace), project: workspace === '/active' ? 'Alpha' : 'Beta' },
    }));
    const { result, rerender } = renderHook(({ ws }: { ws: string }) => useDispatchPlan(ws), {
      initialProps: { ws: '/active' },
    });
    await waitFor(() => expect(result.current.view?.project).toBe('Alpha'));
    rerender({ ws: '/other' });
    await waitFor(() => expect(result.current.view?.project).toBe('Beta'));
    expect(result.current.view?.workspace).toBe('/other');
  });
});
