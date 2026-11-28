/** Five quota figures. A missing reading stays unknown and names its source. */

export const QUOTA_FIELDS = [
  ['subscription_limit', '订阅上限'],
  ['platform_limit', '平台上限'],
  ['reserved', '已预留'],
  ['occupied', '已占用'],
  ['dispatchable', '可派名额'],
] as const;

export interface QuotaUnknown {
  field: string;
  source: string;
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
  occupied: number | null;
  dispatchable: number | null;
  source: string | null;
}

export interface CapacityReading {
  subscriptionLimit: number | null;
  platformLimit: number | null;
  reserved: number | null;
  occupied: number | null;
  dispatchable: number | null;
  unknown: QuotaUnknown[];
  scope?: 'host_shared_pool' | 'workspace_operator';
  scopeId?: string | null;
  revision?: number | null;
  observationMode?: 'snapshot' | 'runtime.v2';
  observedAt?: number | null;
  pools?: PoolObservation[];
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
        dispatchable: capacity.dispatchable,
      }
    : {
        subscription_limit: null,
        platform_limit: null,
        reserved: null,
        occupied: null,
        dispatchable: null,
      };
  const sources = new Map((capacity?.unknown ?? []).map((item) => [item.field, item.source]));
  return QUOTA_FIELDS.map(([field, label]) => {
    const value = values[field];
    if (typeof value === 'number') return { label, text: String(value) };
    return { label, text: `未知 · 来源：${sources.get(field) || MISSING_SOURCE}` };
  });
}
