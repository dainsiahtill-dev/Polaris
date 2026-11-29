import { lazy, Suspense, useEffect, useMemo, useState } from 'react';
import { useSettings } from '@/hooks';
import { useEngineeringRun } from '@/hooks/useEngineeringRun';
import { useFactoryBench } from '@/hooks/useFactoryBench';
import type { EngineeringRole } from '@/services/api.types';
import { RuntimeTransportProvider } from '@/runtime/transport';
import { EngineeringContextView } from '@/app/components/contextos/ContextOSWorkspace';
import { WorkspaceFilesPage } from '@/app/components/workspace-files/WorkspaceFilesPage';
import { RuntimeDiagnosticsWorkspace } from '@/app/components/RuntimeDiagnosticsWorkspace';
import { LegacyRunHistory } from '@/app/components/factory/LegacyRunHistory';
import { BenchPanel } from '@/app/components/factory/BenchPanel';
import { ErrorBoundaryClass } from '@/app/components/ErrorBoundary';
import { Toaster } from '@/app/components/ui/sonner';
import { LauncherWorkspace } from '@/app/launcher/LauncherWorkspace';
import { shouldEnableGlobalBenchObserver } from '@/app/runtimeScope';
import { useRuntime } from './hooks/useRuntime';
import { ConsoleShell, MissionControlView } from './console';
import { agentOpenTarget, resolveBoundInstanceId, resolveWorkerWorkbench } from './dispatch/boundInstance';
import { listInstances } from '@/services/instances';
import {
  IconCompass, IconContext, IconFlask, IconFolder, IconGauge, IconInbox,
  IconLayers, IconMonitor, IconSliders,
} from './console/icons';
import { devLogger } from '@/app/utils/devLogger';

const SettingsModal = lazy(() => import('./components/SettingsModal').then((module) => ({ default: module.SettingsModal })));
const DispatchPage = lazy(() => import('./dispatch/DispatchPage'));

const VIEW_LABELS: Record<View, string> = {
  console: '工程工作台',
  dispatch: '调度总控',
  contextos: 'ContextOS',
  files: '项目文件',
  history: '运行历史',
  diagnostics: '运行诊断',
  bench: '内部 Bench 观测',
};

type View = 'console' | 'dispatch' | 'contextos' | 'files' | 'history' | 'diagnostics' | 'bench';

function isDispatchLocation() {
  return window.location.pathname.replace(/\/$/, '') === '/dispatch' || new URLSearchParams(window.location.search).get('view') === 'dispatch';
}

function readInitialRuntimeScope() {
  const params = new URLSearchParams(window.location.search);
  const readBinding = (...values: unknown[]): string => values.find(
    (value): value is string => typeof value === 'string' && Boolean(value.trim()),
  )?.trim() || '';
  return {
    workspace: readBinding(params.get('workspace'), params.get('polarisWorkspace'), import.meta.env.VITE_POLARIS_WORKSPACE, import.meta.env.VITE_WORKSPACE),
    instance: readBinding(params.get('instance'), params.get('instanceId'), params.get('polarisInstance'), import.meta.env.VITE_POLARIS_INSTANCE_ID),
    globalObserverRequested: readBinding(params.get('globalObserver') ?? import.meta.env.VITE_POLARIS_GLOBAL_BENCH_OBSERVER) === '1',
    run: params.get('engineering_run') || '',
    role: (['pm', 'chief_engineer', 'director', 'qa'] as const).find((id) => id === params.get('engineering_role')) || 'director',
  };
}

/** Engineering is the sole writable product entry; legacy state is observation only. */
function AppContent() {
  const [initial] = useState(readInitialRuntimeScope);
  const { settings, update: updateSettings } = useSettings();
  const [workspace, setWorkspace] = useState(() => initial.workspace || (initial.instance ? '' : settings?.workspace || ''));
  useEffect(() => {
    if (!workspace && !initial.instance && settings?.workspace) setWorkspace(settings.workspace);
  }, [workspace, initial.instance, settings?.workspace]);
  const bindingError = initial.instance && !initial.workspace
    ? '实例缺少 workspace 绑定。请从 Launcher 重新打开该实例。'
    : !workspace ? '尚未绑定工作区。请检查实例入口或系统配置。' : '';
  const [role, setRole] = useState<EngineeringRole>(initial.role);
  const [focusedRun, setFocusedRun] = useState(initial.run);
  const [discoveredInstance, setDiscoveredInstance] = useState<{workspace:string;id:string} | null>(null);
  useEffect(() => {
    if (initial.instance || !workspace) return undefined;
    let cancelled = false;
    void listInstances().then((result) => {
      if (cancelled || !result.ok || !result.data) return;
      const found = resolveBoundInstanceId(result.data.instances, {
        workspace,
        pageOrigin: window.location.origin,
      });
      if (found.instanceId) setDiscoveredInstance({workspace,id:found.instanceId});
    });
    return () => { cancelled = true; };
  }, [initial.instance, workspace]);
  const instanceId = initial.instance || (discoveredInstance?.workspace===workspace?discoveredInstance.id:'');
  const [view, selectView] = useState<View>(() => isDispatchLocation() ? 'dispatch' : 'console');
  const setView = (next: View) => {
    const url = new URL(window.location.href);
    if ((next === 'dispatch') !== isDispatchLocation()) {
      url.pathname = next === 'dispatch' ? '/dispatch' : '/';
      url.searchParams.delete('view');
      url.searchParams.delete('dispatch_source');
      window.history.pushState(window.history.state, '', url);
    }
    selectView(next);
  };
  useEffect(() => {
    const restore = () => selectView(isDispatchLocation() ? 'dispatch' : 'console');
    window.addEventListener('popstate', restore);
    return () => window.removeEventListener('popstate', restore);
  }, []);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsError, setSettingsError] = useState('');
  const engineering = useEngineeringRun({ workspace, sessionId: focusedRun, enabled: !bindingError });
  const internalBenchFlag = String(import.meta.env.VITE_POLARIS_INTERNAL_BENCH ?? '').trim();
  const internalBenchEnabled = internalBenchFlag === '1' || (import.meta.env.DEV && internalBenchFlag !== '0');
  const globalBenchObserverEnabled = shouldEnableGlobalBenchObserver(
    internalBenchEnabled, initial.workspace, initial.globalObserverRequested, initial.instance,
  );
  // Legacy runtime notifications remain read-only observation; they never dispatch work.
  useRuntime({ roles: ['pm', 'chief_engineer', 'director', 'qa'], workspace, includeInternalBench: globalBenchObserverEnabled, tailLines: 240 });
  const bench = useFactoryBench({ enabled: globalBenchObserverEnabled, autoSelect: globalBenchObserverEnabled ? 'newest' : 'none' });
  useEffect(() => {
    const url = new URL(window.location.href);
    url.searchParams.set('engine', 'engineering_v2');
    url.searchParams.set('engineering_role', role);
    if (workspace && (!globalBenchObserverEnabled || engineering.sessionId)) url.searchParams.set('workspace', workspace);
    if (engineering.sessionId) url.searchParams.set('engineering_run', engineering.sessionId);
    else url.searchParams.delete('engineering_run');
    window.history.replaceState(window.history.state, '', url);
  }, [engineering.sessionId, role, workspace, globalBenchObserverEnabled]);
  const launcherUrl = useMemo(() => {
    const url = new URL(window.location.href);
    url.pathname = '/launcher';
    url.searchParams.delete('engineering_run');
    url.searchParams.delete('engineering_role');
    return `${url.pathname}${url.search}`;
  }, []);
  const railIcon = 'h-4.5 w-4.5 shrink-0';
  const railTop = [
    { id: 'console', label: '工程工作台', icon: <IconMonitor className={railIcon} />, pressed: view === 'console', onClick: () => setView('console') },
    { id: 'dispatch', label: '调度总控', icon: <IconLayers className={railIcon} />, pressed: view === 'dispatch', onClick: () => setView('dispatch') },
  ];
  const railMid = [
    { id: 'contextos', label: 'ContextOS', icon: <IconContext className={railIcon} />, pressed: view === 'contextos', onClick: () => setView('contextos') },
    { id: 'files', label: '项目文件', icon: <IconFolder className={railIcon} />, pressed: view === 'files', onClick: () => setView('files') },
    { id: 'history', label: '运行历史', icon: <IconInbox className={railIcon} />, pressed: view === 'history', onClick: () => setView('history') },
    { id: 'diagnostics', label: '运行诊断', icon: <IconGauge className={railIcon} />, pressed: view === 'diagnostics', onClick: () => setView('diagnostics') },
    ...(globalBenchObserverEnabled ? [{ id: 'bench', label: '内部 Bench 观测', icon: <IconFlask className={railIcon} />, pressed: view === 'bench', onClick: () => setView('bench' as View) }] : []),
  ];
  const returnToConsole = () => setView('console');
  const [agentOpenError,setAgentOpenError] = useState('');
  const openAgent = async (identity: { instance: string; workspace: string; runId: string; role?:EngineeringRole }) => {
    setAgentOpenError('');
    const target = agentOpenTarget({ instanceId, workspace }, identity);
    if (target.action === 'missing') {
      setAgentOpenError(target.message);
      return;
    }
    if (target.action === 'remote') {
      try {
        const registry=await listInstances();
        const url=registry.ok && registry.data && resolveWorkerWorkbench(registry.data.instances,identity);
        if (!url)throw new Error('缺少绑定：实例登记没有这个 Agent 的指定工程运行。');
        window.location.assign(url.toString());
      } catch (error) {
        setAgentOpenError(error instanceof Error?error.message:'读取 Agent 实例入口失败。');
      }
      return;
    }
    setFocusedRun(identity.runId);
    setRole(identity.role??'director');
    const url = new URL(window.location.href);
    if (identity.instance) url.searchParams.set('instance', identity.instance);
    url.searchParams.set('workspace', identity.workspace);
    url.searchParams.set('engineering_run', identity.runId);
    url.searchParams.set('engineering_role',identity.role??'director');
    url.searchParams.delete('dispatch_source');
    url.searchParams.delete('view');
    url.pathname='/';
    window.history.pushState(window.history.state,'',url);
    selectView('console');
  };
  return <ErrorBoundaryClass onError={(error) => devLogger.error(error.message)}>
    <ConsoleShell
      workspace={workspace}
      viewLabel={VIEW_LABELS[view]}
      connected={engineering.connected}
      reconnecting={engineering.reconnecting}
      footerStatus={engineering.connected ? '运行中' : '连接断开'}
      railTop={railTop}
      railMid={railMid}
      railBottom={[
        { id: 'settings', label: '系统配置', icon: <IconSliders className={railIcon} />, pressed: settingsOpen, onClick: () => setSettingsOpen(true) },
        { id: 'launcher', label: 'Launcher', icon: <IconCompass className={railIcon} />, href: launcherUrl },
      ]}
    >
      {view === 'dispatch' ? <Suspense fallback={<p role="status" className="p-6">载入调度总控…</p>}><DispatchPage
        workspace={bindingError ? '' : workspace} onOpenEngineering={returnToConsole}
        runId={engineering.projection.snapshot?.workspace === workspace ? engineering.projection.snapshot.session_id : ''}
        instanceId={instanceId} onOpenAgent={openAgent} /></Suspense>
        : bindingError ? <p role="alert" className="p-6 text-sm text-[var(--cx-red)]">{bindingError}</p>
        : view === 'contextos' ? <EngineeringContextView engineering={engineering} workspace={workspace} onBackToMain={returnToConsole} />
            : view === 'files' ? <WorkspaceFilesPage workspace={workspace} onBackToMain={returnToConsole} />
              : view === 'diagnostics' ? <RuntimeDiagnosticsWorkspace workspace={workspace} connectionState={{ live: engineering.connected, reconnecting: engineering.reconnecting, attemptCount: 0 }} onBackToMain={returnToConsole} />
                : view === 'history' ? <LegacyRunHistory workspace={workspace} onBackToMain={returnToConsole} />
                  : view === 'bench' && globalBenchObserverEnabled ? <BenchPanel enabled bench={bench} />
                    : <MissionControlView workspace={workspace} binding={engineering} role={role} />}
      {view==='dispatch' && agentOpenError && <p role="alert" className="px-5 py-2 text-sm text-[var(--cx-red)]">{agentOpenError}</p>}
      {settingsError && <p role="alert" className="border-t border-[var(--cx-line)] bg-[#fbfaf5] px-5 py-2 text-sm text-[var(--cx-red)]">{settingsError}</p>}
      <Suspense fallback={<p role="status" className="border-t border-[var(--cx-line)] bg-[#fbfaf5] px-5 py-2 text-xs text-[var(--cx-ink-dim)]">正在载入系统配置…</p>}>
        {settingsOpen && <SettingsModal isOpen settings={settings} onClose={() => setSettingsOpen(false)} onSave={async (updates) => {
          try { setSettingsError(''); await updateSettings(updates); setSettingsOpen(false); }
          catch (error) { setSettingsError(error instanceof Error ? error.message : '保存配置失败'); }
        }} />}
      </Suspense>
      <Toaster position="bottom-right" />
    </ConsoleShell>
  </ErrorBoundaryClass>;
}

export default function App(): React.ReactElement {
  useEffect(() => {
    const handler = (event: PromiseRejectionEvent) => devLogger.error('[Unhandled Promise Rejection]:', event.reason);
    window.addEventListener('unhandledrejection', handler);
    return () => window.removeEventListener('unhandledrejection', handler);
  }, []);
  const launcherMode = window.location.pathname === '/launcher' || new URLSearchParams(window.location.search).get('launcher') === '1';
  return <RuntimeTransportProvider autoConnect>{launcherMode ? <LauncherWorkspace /> : <AppContent />}</RuntimeTransportProvider>;
}
