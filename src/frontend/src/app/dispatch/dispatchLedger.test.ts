import { describe, expect, it } from 'vitest';
import { buildDispatchLedger } from './dispatchLedger';
import type { PublishedTask, WorkAttempt, WorkPlanView } from './workPlan';

function task(partial: Partial<PublishedTask> & Pick<PublishedTask, 'id' | 'status'>): PublishedTask {
  return {
    deliverable: partial.id,
    kind: 'research',
    package: 'lab',
    waitingOn: [],
    holder: null,
    attemptId: null,
    candidateSha256: null,
    dependsOn: [],
    ...partial,
  };
}

function view(tasks: PublishedTask[], attempts: WorkAttempt[] = []): WorkPlanView {
  return {
    published: true,
    planSha256: 'ab'.repeat(32),
    tasks,
    attempts,
    claimable: [],
    waiting: [],
  } as unknown as WorkPlanView;
}

describe('buildDispatchLedger', () => {
  it('shows a sampling wait on the task row while other agents stay idle', () => {
    const ledger = buildDispatchLedger({
      ...view([task({ id: 'sample', status: 'ready', deliverable: '取样' })]),
      starts: {
        confirmed: 0,
        localUpperBound: 3,
        pairs: [],
        unmatched: [{ taskId: 'sample', reason: '等待取样设备' }],
        idleWorkers: 3,
        unknown: [],
        budget: null,
      },
    });
    expect(ledger?.claimable).toEqual([
      { id: 'sample', title: '取样', actor: null, detail: '等待取样设备' },
    ]);
  });

  it('keeps one selected plan in four columns and names the executor', () => {
    const ledger = buildDispatchLedger(
      view(
        [
          task({ id: 'ready-one', status: 'ready', deliverable: '可领' }),
          task({ id: 'run-one', status: 'claimed', holder: 'director-a', attemptId: 'try-1' }),
          task({ id: 'review-one', status: 'submitted', holder: 'director-b' }),
          task({ id: 'done-one', status: 'accepted' }),
          task({ id: 'wait-one', status: 'blocked', waitingOn: ['ready-one'] }),
        ],
        [
          {
            id: 'try-1',
            taskId: 'run-one',
            agentId: 'director-a',
            poolId: 'cpu',
            status: 'reserved',
            candidate: null,
            artifacts: [],
            capacityScope: null,
            leaseState: null,
            verdictSource: null,
            conflictPath: null,
            retainedVersion: null,
            rejectedVersion: null,
            workerState: 'running',
            runStatus: 'running',
            transitions: [],
            consumedUpstream: null,
          },
        ],
      ),
    );
    expect(ledger?.claimable.map((item) => item.id)).toEqual(['ready-one']);
    expect(ledger?.executing).toEqual([
      { id: 'run-one', title: 'run-one', actor: 'director-a', detail: '执行中' },
    ]);
    expect(ledger?.review.map((item) => item.id)).toEqual(['review-one']);
    expect(ledger?.closed.map((item) => item.id)).toEqual(['done-one']);
    expect(ledger?.held[0]).toMatchObject({ id: 'wait-one', detail: '等待 ready-one' });
  });



  it('names the retained file version on a conflicting integration attempt', () => {
    const retained = 'ab'.repeat(32);
    const ledger = buildDispatchLedger(
      view(
        [task({ id: 'merge', status: 'reserved', attemptId: 'merge-try', deliverable: '合并' })],
        [
          {
            id: 'merge-try',
            taskId: 'merge',
            agentId: 'integrator',
            poolId: 'cpu',
            status: 'reserved',
            candidate: null,
            artifacts: [],
            capacityScope: null,
            leaseState: null,
            verdictSource: null,
            conflictPath: 'shared.txt',
            retainedVersion: retained,
            rejectedVersion: 'cd'.repeat(32),
            workerState: null,
            runStatus: null,
            transitions: [],
            consumedUpstream: null,
          },
        ],
      ),
    );
    expect(ledger?.executing).toEqual([
      { id: 'merge', title: '合并', actor: 'integrator', detail: `不兼容 shared.txt · 可选用 ${retained}` },
    ]);
  });

  it('keeps an operator-accepted acceptance task in review until independent QA verifies it', () => {
    const acceptance = task({
      id: 'accept-product',
      status: 'accepted',
      kind: 'acceptance',
      candidateSha256: 'ab'.repeat(32),
    });
    const base = view([acceptance]);
    const operator = buildDispatchLedger({
      ...base,
      acceptanceTaskId: 'accept-product',
      independentQA: { status: 'unverified', source: 'operator', sessionId: null, candidate: null, reviewSeq: null },
    });
    expect(operator?.closed).toEqual([]);
    expect(operator?.review[0]).toMatchObject({ id: 'accept-product', detail: '操作者裁决不是独立验收' });
    const verified = buildDispatchLedger({
      ...base,
      acceptanceTaskId: 'accept-product',
      independentQA: {
        status: 'verified',
        source: 'engineering_run',
        sessionId: 'qa-run',
        candidate: 'ab'.repeat(32),
        reviewSeq: 4,
      },
    });
    expect(verified?.review).toEqual([]);
    expect(verified?.closed.map((item) => item.id)).toEqual(['accept-product']);
  });
  it('does not invent a ledger before a version is selected', () => {
    expect(buildDispatchLedger(null)).toBeNull();
    expect(buildDispatchLedger({ published: true, planSha256: null, tasks: [] } as unknown as WorkPlanView)).toBeNull();
  });

  it('marks a claimable task only when its start pair is confirmed', () => {
    const ready = task({ id: 'ready-one', status: 'ready', deliverable: '可领' });
    const base = view([ready]);
    const confirmed = buildDispatchLedger({
      ...base,
      starts: {
        confirmed: 1,
        localUpperBound: 1,
        pairs: [{ taskId: 'ready-one', workerInstance: 'alpha', poolId: 'shared' }],
        unmatched: [],
        idleWorkers: 1,
        unknown: [],
        budget: null,
      },
    });
    expect(confirmed?.claimable[0]?.detail).toContain('已确认开工配对');
    const unknown = buildDispatchLedger({
      ...base,
      starts: {
        confirmed: null,
        localUpperBound: 1,
        pairs: [{ taskId: 'ready-one', workerInstance: 'alpha', poolId: 'shared' }],
        unmatched: [],
        idleWorkers: 1,
        unknown: [{ field: 'confirmed', source: '账户余量未披露，不能确认可开工数' }],
        budget: null,
      },
    });
    expect(unknown?.claimable[0]?.detail).not.toContain('已确认开工配对');
  });

  it('shows the close-block reason on a rejected acceptance task instead of a silent hold', () => {
    const acceptance = task({
      id: 'accept-product',
      status: 'rejected',
      kind: 'acceptance',
      failureReason: 'insufficient_evidence',
    });
    const ledger = buildDispatchLedger({
      ...view([acceptance]),
      acceptanceTaskId: 'accept-product',
      independentQA: { status: 'unverified', source: 'operator', sessionId: null, candidate: null, reviewSeq: null },
    });
    expect(ledger?.held).toEqual([
      { id: 'accept-product', title: 'accept-product', actor: null, detail: '占位声明不能关闭产品' },
    ]);
    expect(ledger?.review).toEqual([]);
    expect(ledger?.closed).toEqual([]);
  });

  it('names an older candidate as the close-block reason', () => {
    const ledger = buildDispatchLedger(
      view([
        task({
          id: 'accept-product',
          status: 'rejected',
          kind: 'acceptance',
          failureReason: 'version_mismatch',
        }),
      ]),
    );
    expect(ledger?.held[0]?.detail).toBe('旧候选不能关闭产品');
  });
});
