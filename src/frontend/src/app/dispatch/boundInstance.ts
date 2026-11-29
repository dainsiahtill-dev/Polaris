/** Match the page to one registered instance. Never invent an id. */
import {
  buildInstanceWorkspaceUrl,
  isLauncherWorkspaceOpenable,
  type PolarisInstance,
} from '@/services/instances';
import type { DispatchIdentity } from './dispatchGraph';

export function agentOpenTarget(
  page: { instanceId: string; workspace: string },
  identity: { instance?: string; workspace?: string; runId?: string },
): { action: 'local' } | { action: 'remote' } | { action: 'missing'; message: string } {
  if (!identity.runId || !identity.instance || !identity.workspace || !page.instanceId || !page.workspace) {
    return { action: 'missing', message: '缺少绑定：无法打开指定工程运行。' };
  }
  if (identity.instance === page.instanceId && identity.workspace === page.workspace) return { action: 'local' };
  return { action: 'remote' };
}

export function resolveWorkerWorkbench(
  instances: readonly PolarisInstance[],
  run: DispatchIdentity,
): URL | null {
  const matches = instances.filter((i) => i.instance_id === run.instance && i.workspace === run.workspace);
  if (!run.runId || matches.length !== 1) return null;
  const peer = matches[0];
  if (peer.status !== 'running' || !peer.backend_alive || !peer.token || !isLauncherWorkspaceOpenable(peer))
    return null;
  try {
    const url = new URL(buildInstanceWorkspaceUrl(peer));
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) return null;
    url.pathname = '/';
    url.searchParams.delete('view');
    url.searchParams.delete('dispatch_source');
    url.searchParams.set('engineering_run', run.runId);
    url.searchParams.set('engineering_role', run.role ?? 'director');
    return url;
  } catch {
    return null;
  }
}

export interface BoundInstanceRecord {
  instance_id: string;
  workspace: string;
  frontend_url: string;
  status: string;
  backend_alive?: boolean;
}

export interface BoundInstanceMatch {
  instanceId: string;
  source: string;
}

function originOf(value: string): string {
  try {
    return new URL(value).origin;
  } catch {
    return '';
  }
}

export function resolveBoundInstanceId(
  instances: readonly BoundInstanceRecord[],
  binding: { workspace: string; pageOrigin: string },
): BoundInstanceMatch {
  const workspace = binding.workspace.trim();
  const pageOrigin = binding.pageOrigin.trim().replace(/\/$/, '');
  if (!workspace || !pageOrigin) {
    return { instanceId: '', source: '页面没有工作区或来源' };
  }
  const onPage = instances.filter(
    (item) => item.workspace.trim() === workspace && originOf(item.frontend_url) === pageOrigin,
  );
  const running = onPage.filter((item) => item.status === 'running' && item.backend_alive !== false);
  const chosen = running.length > 0 ? running : onPage;
  const instanceId = chosen.length === 1 ? (chosen[0]?.instance_id.trim() ?? '') : '';
  if (!instanceId) {
    return {
      instanceId: '',
      source:
        onPage.length === 0 ? '实例登记里没有这个工作区的本页实例' : '实例登记里这个工作区有多条本页实例',
    };
  }
  return { instanceId, source: '实例登记' };
}
