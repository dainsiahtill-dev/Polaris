/** Five quota figures. A missing reading stays unknown and names its source. */

export const QUOTA_FIELDS = [
  ['subscription_limit', '订阅上限'],
  ['platform_limit', '平台上限'],
  ['reserved', '已预留'],
  ['occupied', '已占用'],
  ['local_upper_bound', '本地上界'],
  ['dispatchable', '可派名额'],
] as const;

export interface QuotaUnknown {
  field: string;
  source: string;
}

export interface SubjectObservation {
  kind: 'model' | 'role';
  id: string;
  dispatchable: number | null;
  dispatchableSource: string | null;
  source: string | null;
  rateLimited?: boolean;
  disabled?: boolean;
  externalHolds?: number | null;
}

export interface PoolObservation {
  id: string;
  reserved: number | null;
  unknownHolds: number | null;
  observedAt: number | null;
  offered: number | null;
  limitAtClaim: number | null;
  remainderAtClaim: number | null;
  limit: number | null;
  subscriptionLimit?: number | null;
  occupied: number | null;
  localUpperBound: number | null;
  dispatchable: number | null;
  dispatchableSource: string | null;
  source: string | null;
  rateLimited?: boolean;
  disabled?: boolean;
  externalHolds?: number | null;
}

export interface CapacityReading {
  subscriptionLimit: number | null;
  platformLimit: number | null;
  reserved: number | null;
  occupied: number | null;
  localUpperBound: number | null;
  dispatchable: number | null;
  unknown: QuotaUnknown[];
  scope?: 'host_shared_pool' | 'workspace_operator';
  scopeId?: string | null;
  revision?: number | null;
  observationMode?: 'snapshot' | 'runtime.v2';
  observedAt?: number | null;
  pools?: PoolObservation[];
  subjects?: SubjectObservation[];
  externalHolds?: number | null;
}

export interface QuotaLine {
  label: string;
  text: string;
}

const MISSING_SOURCE = '计划读模型没有名额字段';

export function quotaLines(capacity: CapacityReading | null): QuotaLine[] {
  const values: Record<string, number | null> = capacity
    ? {
        subscription_limit: capacity.subscriptionLimit,
        platform_limit: capacity.platformLimit,
        reserved: capacity.reserved,
        occupied: capacity.occupied,
        local_upper_bound: capacity.localUpperBound,
        dispatchable: capacity.dispatchable,
      }
    : {
        subscription_limit: null,
        platform_limit: null,
        reserved: null,
        occupied: null,
        local_upper_bound: null,
        dispatchable: null,
      };
  const sources = new Map((capacity?.unknown ?? []).map((item) => [item.field, item.source]));
  return QUOTA_FIELDS.map(([field, label]) => {
    const value = values[field];
    if (typeof value === 'number') return { label, text: String(value) };
    return { label, text: `未知 · 来源：${sources.get(field) || MISSING_SOURCE}` };
  });
}

export function poolLines(capacity: CapacityReading | null): QuotaLine[] {
  const remainderSource =
    capacity?.unknown.find((item) => item.field === 'dispatchable')?.source || MISSING_SOURCE;
  return (capacity?.pools ?? []).map((pool) => {
    const limit = pool.limit == null ? '未知' : String(pool.limit);
    const occupied = pool.occupied == null ? '未知' : String(pool.occupied);
    const bound = pool.localUpperBound == null ? '未知' : String(pool.localUpperBound);
    const idle = pool.dispatchable != null && !pool.disabled && !pool.rateLimited;
    const left = pool.dispatchable == null ? '未知' : String(pool.dispatchable);
    const remainder = pool.dispatchable == null
      ? pool.dispatchableSource || remainderSource
      : pool.dispatchableSource || '账户读数来源缺失';
    const source = ` · 来源：${remainder}`;
    const allocation = pool.source ? ` · 分配来源 ${pool.source}` : '';
    const account = pool.subscriptionLimit == null ? '' : ` · 账户上限 ${pool.subscriptionLimit}`;
    const limited = pool.disabled ? ' · 停用' : pool.rateLimited ? ' · 限流' : '';
    const external =
      pool.externalHolds == null ? '' : ` · 其他实例占用 ${pool.externalHolds}`;
    return {
      label: pool.id,
      text: `配置并发 ${limit}${account} · 已占用 ${occupied} · 本地上界 ${bound} · ${idle ? '闲置可派' : '可派'} ${left}${external}${limited}${source}${allocation}`,
    };
  });
}

export interface StartPair {
  taskId: string;
  workerInstance: string;
  poolId: string;
}

export interface StartReading {
  confirmed: number | null;
  localUpperBound: number | null;
  pairs: StartPair[];
  unmatched: { taskId: string; reason: string }[];
  idleWorkers: number | null;
  unknown: QuotaUnknown[];
  budget: string | null;
}

export const DISCONNECT_START_SOURCE = '连接中断，不能确认可开工数';
export const STALE_START_SOURCE = '尚无当前可用的实时观测，不能确认可开工数';
const MISSING_START = '计划读模型没有开工字段';
const MISSING_START_FIELD = '计划读模型没有该开工字段';

const START_FIELDS = [
  ['confirmed', '确认开工'],
  ['local_upper_bound', '本地开工上界'],
] as const;



export function externalHoldLine(capacity: CapacityReading | null): QuotaLine {
  const value = capacity?.externalHolds;
  if (typeof value === 'number') return { label: '其他实例占用', text: String(value) };
  return { label: '其他实例占用', text: '未知 · 来源：计划读模型没有其他实例占用字段' };
}

export function subjectLines(capacity: CapacityReading | null): QuotaLine[] {
  return (capacity?.subjects ?? []).map((item) => {
    const left = item.dispatchable == null ? '未知' : String(item.dispatchable);
    const source = item.dispatchableSource
      ? ` · 来源：${item.dispatchableSource}`
      : item.source
        ? ` · 来源：${item.source}`
        : '';
    const held = item.disabled ? ' · 停用' : item.rateLimited ? ' · 限流' : '';
    return { label: item.id, text: `${item.kind === 'model' ? '模型' : '角色'} · 可派 ${left}${held}${source}` };
  });
}

export function startLines(starts: StartReading | null): QuotaLine[] {
  const values: Record<string, number | null> = starts
    ? { confirmed: starts.confirmed, local_upper_bound: starts.localUpperBound }
    : { confirmed: null, local_upper_bound: null };
  const sources = new Map((starts?.unknown ?? []).map((item) => [item.field, item.source]));
  const missing = starts ? MISSING_START_FIELD : MISSING_START;
  return START_FIELDS.map(([field, label]) => {
    const value = values[field];
    if (typeof value === 'number') return { label, text: String(value) };
    return { label, text: `未知 · 来源：${sources.get(field) || missing}` };
  });
}


export function concealDispatchable<T extends CapacityReading>(capacity: T, source: string): T {
  return {
    ...capacity,
    dispatchable: null,
    unknown: [
      { field: 'dispatchable', source },
      ...capacity.unknown.filter((item) => item.field !== 'dispatchable'),
    ],
    pools: capacity.pools?.map((pool) => ({ ...pool, dispatchable: null, dispatchableSource: source })),
    subjects: capacity.subjects?.map((item) => ({ ...item, dispatchable: null, dispatchableSource: source })),
  };
}

export function concealConfirmedStarts(starts: StartReading | null, source: string): StartReading | null {
  if (!starts) return starts;
  return {
    ...starts,
    confirmed: null,
    unknown: [...starts.unknown.filter((item) => item.field !== 'confirmed'), { field: 'confirmed', source }],
  };
}
