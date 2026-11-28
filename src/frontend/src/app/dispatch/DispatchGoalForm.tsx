import { useEffect, useRef, useState, type FormEvent } from 'react';
import { authorWorkPlan } from '@/services/engineeringRunService';

const record = (value: unknown): value is Record<string, unknown> =>
  !!value && typeof value === 'object' && !Array.isArray(value);
async function keyFor(input: string): Promise<string> {
  if (globalThis.crypto?.subtle) {
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(input));
    return 'goal-' + Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
  }
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return 'goal-' + Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

export function DispatchGoalForm({
  workspace,
  onPublished,
}: {
  workspace: string;
  onPublished: (key: string) => void;
}) {
  const [project, setProject] = useState(''),
    [goal, setGoal] = useState(''),
    [materials, setMaterials] = useState('');
  const [busy, setBusy] = useState(false),
    [message, setMessage] = useState('');
  const active = useRef(false),
    alive = useRef(true);
  const previous = useRef<{ input: string; key: string } | null>(null);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (active.current || !workspace || !project.trim() || !goal.trim()) return;
    active.current = true;
    setBusy(true);
    setMessage('');
    try {
      const body = {
        workspace,
        project: project.trim(),
        goal: goal.trim(),
        materials: materials
          .split(/\r?\n/)
          .map((x) => x.trim())
          .filter(Boolean),
      };
      const input = JSON.stringify(body);
      if (previous.current?.input !== input) previous.current = { input, key: await keyFor(input) };
      const key = previous.current.key;
      const result = await authorWorkPlan({ ...body, request_key: key });
      if (!alive.current) return;
      if (!result.ok) throw new Error(result.error || '规划没有发布');
      const raw = result.data;
      const view = record(raw) && record(raw.view) ? raw.view : raw;
      if (
        !record(view) ||
        view.published !== true ||
        view.request_key !== key ||
        view.workspace !== workspace ||
        typeof view.plan_sha256 !== 'string' ||
        !/^[a-f0-9]{64}$/.test(view.plan_sha256)
      )
        throw new Error('发布回执与当前项目请求不匹配');
      setMessage('计划已发布 · ' + view.plan_sha256.slice(0, 12));
      onPublished(key);
    } catch (error) {
      if (alive.current)
        setMessage(error instanceof Error ? error.message : '规划未确认，请按同一请求核对。');
    } finally {
      active.current = false;
      if (alive.current) setBusy(false);
    }
  }
  return (
    <details className="mx-3 mt-3 rounded-lg border border-[var(--cx-line)] bg-[var(--cx-paper)] px-4 py-2 md:mx-6">
      <summary className="cursor-pointer text-sm font-semibold text-[var(--cx-teal)]">从目标发布计划</summary>
      <form onSubmit={submit} className="mt-3 grid gap-3 text-sm">
        <label className="grid gap-1">
          项目标识
          <input
            className="cx-input"
            required
            pattern="[A-Za-z0-9](?:[A-Za-z0-9._]|-){0,80}"
            maxLength={81}
            value={project}
            disabled={busy}
            onChange={(e) => setProject(e.target.value)}
            placeholder="my-project"
          />
        </label>
        <label className="grid gap-1">
          客户目标
          <textarea
            className="cx-input"
            required
            rows={2}
            value={goal}
            disabled={busy}
            onChange={(e) => setGoal(e.target.value)}
          />
        </label>
        <label className="grid gap-1">
          已有材料（每行一项）
          <textarea
            className="cx-input"
            rows={2}
            value={materials}
            disabled={busy}
            onChange={(e) => setMaterials(e.target.value)}
          />
        </label>
        <div>
          <button
            type="submit"
            className="rounded-md bg-[var(--cx-teal)] px-3 py-2 text-white disabled:opacity-50"
            disabled={busy || !workspace || !goal.trim() || !project.trim()}
          >
            {busy ? 'PM / CE 正在规划…' : '由 PM / CE 规划并发布'}
          </button>
        </div>
        {message && (
          <p role="status" className="break-words">
            {message}
          </p>
        )}
      </form>
    </details>
  );
}
