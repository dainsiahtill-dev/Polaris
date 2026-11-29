import { buildDispatchLedger, type LedgerItem } from './dispatchLedger';
import type { WorkPlanView } from './workPlan';

const COLUMNS = [
  ['claimable', '等待领取'],
  ['executing', '执行中'],
  ['review', '等待审核'],
  ['closed', '已闭合'],
] as const;

/** Selected-plan ledger. It does not offer claim or submit controls. */
export function DispatchLedger({ view }: { view: WorkPlanView | null }) {
  const ledger = buildDispatchLedger(view);
  if (!ledger) return null;
  return (
    <section aria-label="任务账本" className="rounded-lg border border-[var(--cx-line)] bg-white px-4 py-4">
      <h2 className="text-base">任务账本</h2>
      <p className="mt-1 text-sm text-[var(--cx-ink-dim)]">只读当前选定计划。领取和提交仍不在这个页面。</p>
      <div className="mt-3 grid gap-3 md:grid-cols-4">
        {COLUMNS.map(([key, label]) => (
          <LedgerColumn key={key} label={label} items={ledger[key]} />
        ))}
      </div>
      {ledger.held.length > 0 && (
        <div className="mt-3">
          <h3 className="text-sm">未进入这四列</h3>
          <LedgerList items={ledger.held} empty="没有" />
        </div>
      )}
    </section>
  );
}

function LedgerColumn({ label, items }: { label: string; items: LedgerItem[] }) {
  return (
    <div data-ledger-column={label}>
      <h3 className="text-sm">{label}</h3>
      <LedgerList items={items} empty={`没有${label}的任务。`} />
    </div>
  );
}

function LedgerList({ items, empty }: { items: LedgerItem[]; empty: string }) {
  if (!items.length) return <p className="mt-2 text-sm text-[var(--cx-ink-dim)]">{empty}</p>;
  return (
    <ul className="mt-2 space-y-2 text-sm">
      {items.map((item) => (
        <li key={item.id}>
          <span className="font-medium">{item.id}</span>
          <span className="mt-1 block text-[var(--cx-ink-dim)]">
            {item.title}
            {item.actor ? ` · ${item.actor}` : ''}
            {` · ${item.detail}`}
          </span>
        </li>
      ))}
    </ul>
  );
}

