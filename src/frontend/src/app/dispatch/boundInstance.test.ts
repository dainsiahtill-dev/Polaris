import { describe, expect, it } from 'vitest';
import { resolveBoundInstanceId, resolveWorkerWorkbench, type BoundInstanceRecord } from './boundInstance';
import type { PolarisInstance } from '@/services/instances';

const forward: BoundInstanceRecord = {
  instance_id: 'forward-kit-20261128',
  workspace: '/home/dains/.polaris/acceptance/forward-kit-20261128',
  frontend_url: 'http://127.0.0.1:6691',
  status: 'running',
  backend_alive: true,
};

describe('resolveBoundInstanceId', () => {
  it('uses the one running instance for this workspace and page', () => {
    const stoppedOther: BoundInstanceRecord = {
      instance_id: 'engineering-old',
      workspace: '/tmp/other',
      frontend_url: 'http://127.0.0.1:6691',
      status: 'stopped',
      backend_alive: false,
    };
    const match = resolveBoundInstanceId([stoppedOther, forward], {
      workspace: forward.workspace,
      pageOrigin: 'http://127.0.0.1:6691',
    });
    expect(match).toEqual({ instanceId: 'forward-kit-20261128', source: '实例登记' });
  });

  it('does not choose when two running records share the page', () => {
    const second = { ...forward, instance_id: 'forward-other' };
    const match = resolveBoundInstanceId([forward, second], {
      workspace: forward.workspace,
      pageOrigin: 'http://127.0.0.1:6691',
    });
    expect(match.instanceId).toBe('');
    expect(match.source).toBe('实例登记里这个工作区有多条本页实例');
  });

  it('stays empty when the workspace has no record on this page', () => {
    const match = resolveBoundInstanceId([forward], {
      workspace: '/somewhere/else',
      pageOrigin: 'http://127.0.0.1:6691',
    });
    expect(match.instanceId).toBe('');
    expect(match.source).toBe('实例登记里没有这个工作区的本页实例');
  });
});

describe('worker workbench binding', () => {
  const peer = {
    ...forward,
    token: 'child-scoped-test',
    backend_url: 'http://127.0.0.1:9066',
  } as PolarisInstance;
  const run = {
    instance: peer.instance_id,
    workspace: peer.workspace,
    runId: 'child-run',
    role: 'director',
  } as const;
  it('uses the registered child origin, child credential and exact execution role', () => {
    const url = resolveWorkerWorkbench([peer], run);
    expect(url?.origin).toBe(new URL(peer.frontend_url).origin);
    expect(Object.fromEntries(url!.searchParams)).toMatchObject({
      instance: peer.instance_id,
      workspace: peer.workspace,
      engineering_run: 'child-run',
      engineering_role: 'director',
      token: 'child-scoped-test',
    });
  });
  it('requires a unique live workspace binding with its own access credential', () => {
    expect(resolveWorkerWorkbench([peer], { ...run, workspace: '/wrong' })).toBeNull();
    expect(resolveWorkerWorkbench([peer, peer], run)).toBeNull();
    expect(resolveWorkerWorkbench([{ ...peer, token: '' }], run)).toBeNull();
    expect(resolveWorkerWorkbench([{ ...peer, backend_alive: false }], run)).toBeNull();
    expect(resolveWorkerWorkbench([{ ...peer, frontend_url: 'javascript:alert(0)' }], run)).toBeNull();
  });
});
