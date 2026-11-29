import { closeBlockDetail, statusLabel } from './dispatchGraph';
import type { PublishedTask, WorkAttempt, WorkPlanView } from './workPlan';

/** Four columns of one selected plan. This is a read of the current snapshot, not a claim control. */

export interface LedgerItem {
  id: string;
  title: string;
  actor: string | null;
  detail: string;
}

export interface DispatchLedger {
  claimable: LedgerItem[];
  executing: LedgerItem[];
  review: LedgerItem[];
  closed: LedgerItem[];
  held: LedgerItem[];
}

const CLAIMABLE = new Set(['ready', 'returned']);
const EXECUTING = new Set(['claimed', 'running', 'reserved', 'occupied']);
const REVIEW = new Set(['submitted', 'in_review']);
const CLOSED = new Set(['accepted']);

export function buildDispatchLedger(view: WorkPlanView | null): DispatchLedger | null {
  if (!view?.published || !view.planSha256) return null;
  const ledger: DispatchLedger = { claimable: [], executing: [], review: [], closed: [], held: [] };
  for (const task of sourceTasks(view)) {
    const attempt = task.attemptId ? view.attempts.find((item) => item.id === task.attemptId) : undefined;
    const item: LedgerItem = {
      id: task.id,
      title: task.deliverable || task.id,
      actor: attempt?.agentId || task.holder,
      detail: attempt?.conflictPath
        ? `不兼容 ${attempt.conflictPath}${attempt.retainedVersion ? ` · 可选用 ${attempt.retainedVersion}` : ''}`
        : detailFor(task, attempt),
    };
    const closeBlock = closeBlockDetail(task);
    if (closeBlock) item.detail = closeBlock;
    const acceptanceVerified =
      view.independentQA?.status === 'verified' &&
      view.independentQA.source === 'engineering_run' &&
      view.independentQA.candidate === task.candidateSha256;
    if (task.id === view.acceptanceTaskId && task.status === 'accepted' && !acceptanceVerified) {
      item.detail = '操作者裁决不是独立验收';
      ledger.review.push(item);
    } else if (CLAIMABLE.has(task.status)) {
      const blocked = view.starts?.unmatched.find((row) => row.taskId === task.id)?.reason;
      if (blocked) item.detail = blocked;
      else if (view.starts?.confirmed != null && view.starts.pairs.some((pair) => pair.taskId === task.id))
        item.detail = item.detail ? item.detail + ' · 已确认开工配对' : '已确认开工配对';
      ledger.claimable.push(item);
    }
    else if (EXECUTING.has(task.status)) ledger.executing.push(item);
    else if (REVIEW.has(task.status)) ledger.review.push(item);
    else if (CLOSED.has(task.status)) ledger.closed.push(item);
    else ledger.held.push(item);
  }
  return ledger;
}

function sourceTasks(view: WorkPlanView): PublishedTask[] {
  if (view.tasks.length) return view.tasks;
  const known = new Map<string, PublishedTask>();
  for (const task of view.claimable) {
    known.set(task.id, {
      ...task,
      status: 'ready',
      waitingOn: [],
      holder: null,
      attemptId: null,
      candidateSha256: null,
      dependsOn: [],
    });
  }
  for (const task of view.waiting) {
    const prior = known.get(task.id);
    known.set(task.id, {
      id: task.id,
      deliverable: prior?.deliverable || task.id,
      kind: prior?.kind || '',
      package: prior?.package || '',
      status: task.status,
      waitingOn: task.waitingOn,
      holder: task.holder,
      attemptId: task.attemptId,
      candidateSha256: task.candidateSha256,
      dependsOn: prior?.dependsOn || [],
    });
  }
  return [...known.values()];
}

function detailFor(task: PublishedTask, attempt: WorkAttempt | undefined): string {
  if (attempt?.workerState === 'running' && attempt.runStatus === 'running') return '执行中';
  if (task.waitingOn.length) return `等待 ${task.waitingOn.join('、')}`;
  return statusLabel(task.status);
}
