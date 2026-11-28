import { useEffect, useRef, useState } from 'react';
import { dispatchReadyWork } from '@/services/engineeringRunService';

const record = (value: unknown): value is Record<string, unknown> =>
  !!value && typeof value === 'object' && !Array.isArray(value);
const statusLabels: Record<string, string> = {
  dispatched: '已派发',
  running: '执行中',
  settled: '已结束',
  skipped: '已跳过',
  blocked: '受阻',
  unknown: '效果待核对',
};
export function DispatchBatch({
  workspace,
  version,
  requestKey,
}: {
  workspace: string;
  version: string;
  requestKey: string;
}) {
  const active = useRef(false),
    mounted = useRef(true);
  const [pending, setPending] = useState(false),
    [error, setError] = useState(''),
    [rows, setRows] = useState<string[] | null>(null);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  async function dispatch() {
    if (active.current) return;
    active.current = true;
    setPending(true);
    setRows(null);
    setError('');
    try {
      const response = await dispatchReadyWork(workspace, version);
      if (!response.ok) throw new Error(response.error || '派发未确认，请核对执行记录。');
      const v = response.data;
      if (
        !record(v) ||
        v.plan_sha256 !== version ||
        v.request_key !== requestKey ||
        !record(v.view) ||
        v.view.workspace !== workspace ||
        !Array.isArray(v.results)
      )
        throw new Error('派发回执与当前计划不符。');
      const result = v.results.map((item) => {
        if (!record(item) || typeof item.task_id !== 'string' || typeof item.status !== 'string')
          throw new Error('无法读取任务的派发回执。');
        return [item.task_id, statusLabels[item.status] ?? item.status, item.agent_id, item.reason]
          .filter((s) => typeof s === 'string' && s)
          .join(' · ');
      });
      if (mounted.current) setRows(result);
    } catch (e) {
      if (mounted.current) setError(e instanceof Error ? e.message : '派发未确认，请核对执行记录。');
    } finally {
      active.current = false;
      if (mounted.current) setPending(false);
    }
  }
  return (
    <div className="mt-3 text-sm">
      <button
        type="button"
        className="rounded-md bg-[var(--cx-teal)] px-3 py-2 font-semibold text-white disabled:opacity-60"
        disabled={pending}
        onClick={() => void dispatch()}
      >
        {pending ? '正在派发…' : '派发就绪任务'}
      </button>
      {error && (
        <p role="alert" className="mt-2 text-[var(--cx-red)]">
          {error}
        </p>
      )}
      {rows && (
        <div role="status" className="mt-2">
          {rows.length ? (
            <ul>
              {rows.map((row, i) => (
                <li key={i}>{row}</li>
              ))}
            </ul>
          ) : (
            '本批没有可派发的支线。'
          )}
        </div>
      )}
    </div>
  );
}
