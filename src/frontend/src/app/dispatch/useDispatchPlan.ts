import { useCallback, useEffect, useRef, useState } from 'react';
import { useConnectionState, useMessageHandler, useTransportActions } from '@/runtime/transport';
import { normalizeRuntimeWorkspacePath } from '@/app/hooks/_runtimeEventFilter';
import { getWorkPlan } from '@/services/engineeringRunService';
import { DISCONNECT_START_SOURCE, concealConfirmedStarts } from './quota';
import { concealDispatchable } from './quota';
import { parseCapacity, parseWorkPlanView, type PlanVersion, type WorkPlanView } from './workPlan';

export const WORK_PLAN_CHANNEL = 'status.work_plan';
export const CAPACITY_CHANNEL = 'status.capacity';
interface Snapshot {
  scope: string;
  view: WorkPlanView | null;
  versions: PlanVersion[];
  catalogRevision: number;
  error: string;
  stale: string;
  loading: boolean;
  acknowledged: boolean;
  capacityAcknowledged: boolean;
  readAt: string | null;
}
const initial = (scope: string): Snapshot => ({
  scope,
  view: null,
  versions: [],
  catalogRevision: 0,
  error: '',
  stale: '',
  loading: false,
  acknowledged: false,
  capacityAcknowledged: false,
  readAt: null,
});
const object = (x: unknown): x is Record<string, unknown> =>
  typeof x === 'object' && x !== null && !Array.isArray(x);
const sameWorkspace = (left: unknown, right: string) =>
  typeof left === 'string' &&
  !!right &&
  normalizeRuntimeWorkspacePath(left) === normalizeRuntimeWorkspacePath(right);
const integer = (x: unknown): x is number => typeof x === 'number' && Number.isSafeInteger(x) && x >= 0;

async function expandPlan(body: Record<string, unknown>): Promise<unknown> {
  const encoded = body.encoded_view,
    expected = body.view_bytes;
  if (
    body.view_encoding !== 'gzip+base64' ||
    body.view !== undefined ||
    typeof encoded !== 'string' ||
    encoded.length > 120 * 1024 ||
    !integer(expected) ||
    expected < 1 ||
    expected > 4 * 1024 * 1024
  )
    throw new Error('计划推送的编码或大小无效。');
  if (typeof DecompressionStream === 'undefined') throw new Error('浏览器无法解压此计划，请重新读取。');
  const bytes = Uint8Array.from(atob(encoded), (c) => c.charCodeAt(0));
  const reader = new Response(bytes).body!.pipeThrough(new DecompressionStream('gzip')).getReader();
  const text = new TextDecoder('utf-8', { fatal: true });
  const parts: string[] = [];
  let size = 0;
  try {
    while (true) {
      const chunk = await reader.read();
      if (chunk.done) break;
      size += chunk.value.byteLength;
      if (size > expected) throw new Error('计划推送的展开长度超出声明。');
      parts.push(text.decode(chunk.value, { stream: true }));
    }
    if (size !== expected) throw new Error('计划推送的长度不完整。');
    parts.push(text.decode());
    return JSON.parse(parts.join(''));
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}


const DISCONNECT_DISPATCHABLE = '连接中断，不能确认可派数';

function unknownDispatchable(capacity: NonNullable<WorkPlanView['capacity']>): NonNullable<WorkPlanView['capacity']> {
  return concealDispatchable(capacity, DISCONNECT_DISPATCHABLE);
}

export function useDispatchPlan(workspace: string, key?: string) {
  const connection = useConnectionState();
  const { subscribeChannels } = useTransportActions();
  const { registerMessageHandler } = useMessageHandler();
  const scope = JSON.stringify([workspace, key ?? null]);
  const currentScope = useRef(scope);
  currentScope.current = scope;
  const [snapshot, setSnapshot] = useState<Snapshot>(() => initial(scope));
  const latestRead = useRef<() => Promise<void>>(async () => {});
  const disconnect = useRef<() => void>(() => {});
  const catalog = useRef({ workspace, versions: [] as PlanVersion[], revision: 0 });
  const refresh = useCallback(() => latestRead.current(), []);

  useEffect(() => {
    let disposed = false,
      readId = 0,
      resync = 0,
      confirmed = false,
      confirmedPool = false;
    if (catalog.current.workspace !== workspace) catalog.current = { workspace, versions: [], revision: 0 };
    let model = {
      ...initial(scope),
      versions: catalog.current.versions,
      catalogRevision: catalog.current.revision,
    };
    const floor = new Map<string, number>();
    const active = () => !disposed && currentScope.current === scope;
    const change = (fn: (old: Snapshot) => Snapshot) => {
      if (!active()) return;
      model = fn(model);
      catalog.current = { workspace, versions: model.versions, revision: model.catalogRevision };
      setSnapshot(model);
    };
    setSnapshot(model);
    disconnect.current = () => {
      confirmed = false;
      confirmedPool = false;
      change((old) => ({
        ...old,
        acknowledged: false,
        capacityAcknowledged: false,
        view: old.view
          ? {
              ...old.view,
              ...(old.view.capacity ? { capacity: unknownDispatchable(old.view.capacity) } : {}),
              starts: concealConfirmedStarts(old.view.starts, DISCONNECT_START_SOURCE),
            }
          : old.view,
      }));
    };
    function accept(view: WorkPlanView, source: 'snapshot' | 'push', demand: number) {
      change((old) => {
        const newCatalog = view.catalogRevision ?? view.plans?.length ?? 0;
        const versions = view.plans?.length && newCatalog >= old.catalogRevision ? view.plans : old.versions;
        const catalogRevision = Math.max(newCatalog, old.catalogRevision);
        const base = {
          ...old,
          versions,
          catalogRevision,
          acknowledged: old.acknowledged || source === 'push',
        };
        const previousCapacity = old.view?.capacity,
          nextCapacity = view.capacity;
        const capacity =
          previousCapacity?.scopeId &&
          previousCapacity.scopeId === nextCapacity?.scopeId &&
          (previousCapacity.revision ?? -1) > (nextCapacity.revision ?? -1)
            ? previousCapacity
            : nextCapacity;
        if (key && view.requestKey !== key) return base;
        if (!key && versions.length > 1 && view.planSha256) {
          // A second version is a choice. Never silently replace or combine its tasks with the first.
          const catalogOnly: WorkPlanView = {
            published: true,
            workspace,
            plans: versions,
            catalogRevision,
            capacity: capacity?.scope === 'host_shared_pool' ? capacity : null,
            starts: null,
            revision: null,
            planSha256: null,
            requestKey: null,
            project: null,
            tasks: [],
            attempts: [],
            claimable: [],
            waiting: [],
            acceptanceOwner: null,
            acceptanceTaskId: null,
            acceptanceStatus: null,
            acceptanceCandidate: null,
            independentQA: null,
            criteria: [],
            productOutcome: null,
            planOutcome: null,
            planning: { source: 'unattested', roles: [] },
            goal: null,
            materials: [],
            reverse: null,
            openTasks: [],
            openQuestions: [],
            marginalMode: 'select_version',
            marginalUseful: false,
            marginalTaskIds: [],
            earlierDelivery: '请选择计划版本。',
            notice: '请选择计划版本。',
          };
          return { ...base, view: catalogOnly, stale: '', error: '', readAt: new Date().toISOString() };
        }
        if (!key && newCatalog < old.catalogRevision) return base;
        const rev = view.revision ?? -1,
          sha = view.planSha256;
        if (
          sha &&
          (rev < (floor.get(sha) ?? -1) || (old.view?.planSha256 === sha && rev < (old.view.revision ?? -1)))
        )
          return base;
        if (source === 'snapshot' && demand < resync) return base;
        if (sha && rev >= 0) floor.set(sha, rev);
        if (source === 'push' && sha === old.view?.planSha256 && rev === old.view?.revision && !old.stale)
          return base;
        const effective = capacity === view.capacity ? view : { ...view, capacity };
        return { ...base, view: effective, stale: '', error: '', readAt: new Date().toISOString() };
      });
    }
    const read = async () => {
      if (!active() || !workspace) return;
      const atStart = model.view;
      const id = ++readId,
        demand = resync;
      change((old) => ({ ...old, loading: true }));
      try {
        const result = await getWorkPlan(workspace, key);
        if (!active() || id !== readId) return;
        if (!result.ok) throw new Error(result.error || '项目计划不可用');
        const parsed = parseWorkPlanView(result.data);
        if (parsed.workspace && !sameWorkspace(parsed.workspace, workspace))
          throw new Error('计划工作区与当前绑定不符');
        if (key && parsed.requestKey !== key) throw new Error('读取的计划版本与选择不符');
        accept(parsed, 'snapshot', demand);
      } catch (e) {
        if (active() && id === readId && model.view === atStart)
          change((old) => ({
            ...old,
            error: e instanceof Error ? e.message : '读取计划失败',
            stale: old.view ? '最近一次读取失败，保留上次观测。' : old.stale,
          }));
      } finally {
        if (active() && id === readId) change((old) => ({ ...old, loading: false }));
      }
    };
    latestRead.current = read;
    if (!workspace) {
      change((old) => ({ ...old, error: '尚未绑定工作区' }));
      return () => {
        disposed = true;
      };
    }
    const unregister = registerMessageHandler((raw: unknown) => {
      if (!active() || !object(raw) || raw.protocol !== 'runtime.v2') return;
      if (raw.type === 'SUBSCRIBED' && object(raw.payload) && Array.isArray(raw.payload.channels)) {
        const plan = raw.payload.channels.includes(WORK_PLAN_CHANNEL);
        const pool =
          raw.payload.channels.includes(CAPACITY_CHANNEL) &&
          model.view?.capacity?.observationMode === 'runtime.v2';
        if ((plan && !confirmed) || (pool && !confirmedPool)) {
          confirmed = confirmed || plan;
          confirmedPool = confirmedPool || pool;
          change((old) => ({ ...old, acknowledged: confirmed, capacityAcknowledged: confirmedPool }));
          // This one hydration follows the server acknowledgement; an earlier read may predate admission.
          void read();
        }
        return;
      }
      if (
        raw.type === 'ERROR' &&
        object(raw.payload) &&
        (raw.payload.channel === WORK_PLAN_CHANNEL ||
          String(raw.payload.message ?? '').includes(WORK_PLAN_CHANNEL))
      ) {
        confirmed = false;
        change((old) => ({ ...old, acknowledged: false, stale: '计划频道订阅失败，请核对连接。' }));
        return;
      }
      if (raw.type === 'RESYNC_REQUIRED') {
        resync++;
        change((old) => ({ ...old, stale: '推送记录有缺口，请重新读取计划。' }));
        return;
      }
      if (
        raw.type === 'ERROR' &&
        object(raw.payload) &&
        (raw.payload.channel === CAPACITY_CHANNEL ||
          String(raw.payload.message ?? '').includes(CAPACITY_CHANNEL))
      ) {
        confirmedPool = false;
        change((old) => ({ ...old, capacityAcknowledged: false }));
        return;
      }
      if (raw.type !== 'EVENT' || !object(raw.event)) return;
      const event = raw.event,
        body = event.payload;
      const eventKind = event.type ?? event.kind ?? event.event_type;
      if (event.channel === CAPACITY_CHANNEL) {
        const cap = model.view?.capacity;
        if (
          eventKind !== 'capacity.changed' ||
          !object(body) ||
          !sameWorkspace(body.workspace, workspace) ||
          !cap?.scopeId ||
          cap.observationMode !== 'runtime.v2' ||
          cap.scopeId !== body.scope_id ||
          !integer(body.revision) ||
          body.revision <= (cap.revision ?? -1)
        )
          return;
        try {
          const data = parseCapacity(body.capacity);
          if (
            data?.scope !== 'host_shared_pool' ||
            data.scopeId !== cap.scopeId ||
            data.revision !== body.revision ||
            data.observationMode !== 'runtime.v2'
          )
            return;
          change((old) =>
            old.view ? { ...old, capacityAcknowledged: true, view: { ...old.view, capacity: data } } : old,
          );
        } catch {
          change((old) => ({
            ...old,
            capacityAcknowledged: false,
            stale: '共享名额投影不可用，请重新读取。',
          }));
        }
        return;
      }
      if (event.channel !== WORK_PLAN_CHANNEL) return;
      if (eventKind !== undefined && eventKind !== 'work_plan.changed') return;
      if (
        !object(body) ||
        !sameWorkspace(body.workspace, workspace) ||
        typeof body.plan_sha256 !== 'string' ||
        typeof body.request_key !== 'string' ||
        !integer(body.revision) ||
        !integer(body.catalog_revision)
      )
        return;
      const sha = body.plan_sha256,
        rev = body.revision;
      if (rev < (floor.get(sha) ?? -1)) return;
      if (body.requires_snapshot === true) {
        if (key && key !== body.request_key) return;
        floor.set(sha, rev);
        resync++;
        change((old) => ({ ...old, acknowledged: true, stale: '变更超过推送范围，请重新读取计划。' }));
        return;
      }
      const demand = resync,
        envelopeKey = body.request_key,
        catalogRevision = body.catalog_revision;
      function apply(rawView: unknown) {
        if (!active() || demand < resync || rev < (floor.get(sha) ?? -1)) return;
        const parsed = parseWorkPlanView(rawView);
        if (
          !sameWorkspace(parsed.workspace, workspace) ||
          parsed.requestKey !== envelopeKey ||
          parsed.planSha256 !== sha ||
          parsed.revision !== rev ||
          parsed.catalogRevision !== catalogRevision
        )
          throw new Error('推送计划的身份或版本不符');
        accept(parsed, 'push', demand);
      }
      function invalid(e: unknown) {
        if (demand === resync && rev >= (floor.get(sha) ?? -1) && (!key || key === envelopeKey))
          change((old) => ({ ...old, stale: e instanceof Error ? e.message : '推送计划不可用' }));
      }
      if (body.view_encoding !== undefined) void expandPlan(body).then(apply).catch(invalid);
      else {
        try {
          apply(body.view);
        } catch (e) {
          invalid(e);
        }
      }
    });
    const unsubscribe = subscribeChannels([{ channel: WORK_PLAN_CHANNEL, tailLines: 0 }]);
    void read();
    return () => {
      disposed = true;
      unregister();
      unsubscribe();
    };
  }, [workspace, key, scope, registerMessageHandler, subscribeChannels]);
  useEffect(() => {
    if (!connection.connected) disconnect.current();
  }, [connection.connected]);
  const current = snapshot.scope === scope ? snapshot : initial(scope);
  const sharedScope =
    current.view?.capacity?.observationMode === 'runtime.v2' ? current.view.capacity.scopeId : null;
  useEffect(() => {
    if (!workspace || !sharedScope) return;
    return subscribeChannels([{ channel: CAPACITY_CHANNEL, tailLines: 0 }]);
  }, [workspace, sharedScope, subscribeChannels]);
  return {
    ...current,
    refresh,
    connected: connection.connected,
    reconnecting: connection.reconnecting,
    live: connection.connected && current.acknowledged && !current.stale,
    capacityLive: connection.connected && current.capacityAcknowledged && !!sharedScope && !current.stale,
    connectionError: connection.error,
  };
}
