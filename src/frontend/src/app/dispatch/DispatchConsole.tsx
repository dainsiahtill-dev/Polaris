import { useMemo, useState } from 'react';
import { DispatchLedger } from './DispatchLedger';
import { DispatchScene } from './DispatchScene';
import { DispatchGoalForm } from './DispatchGoalForm';
import { DispatchBatch } from './DispatchBatch';
import type { DispatchAgent, DispatchIdentity } from './dispatchGraph';
import { closeBlockDetail, statusLabel } from './dispatchGraph';
import { useDispatchPlan } from './useDispatchPlan';
import { STALE_START_SOURCE, concealConfirmedStarts, concealDispatchable, externalHoldLine, poolLines, quotaLines, startLines, subjectLines } from './quota';
import { WORK_PLAN_PROMPTS, type WorkPlanView } from './workPlan';

const QUESTIONS = [
  { id: 'remaining_work', prompt: WORK_PLAN_PROMPTS[0] },
  { id: 'ready_today', prompt: WORK_PLAN_PROMPTS[1] },
  { id: 'marginal_agent', prompt: WORK_PLAN_PROMPTS[2] },
] as const;

export type { DispatchAgent, DispatchIdentity } from './dispatchGraph';
const NO_AGENTS: DispatchAgent[] = [];

interface Props {
  workspace: string;
  onOpenEngineering: () => void;
  workers?: DispatchAgent[];
  runId?: string;
  instanceId?: string;
  onOpenAgent?: (identity: DispatchIdentity) => void;
}

/** Project projection. One Agent's run stays on the engineering workbench. */
export function DispatchConsole({
  workspace,
  onOpenEngineering,
  workers = NO_AGENTS,
  runId = '',
  instanceId = '',
  onOpenAgent,
}: Props) {
  const [selection, setSelection] = useState<{ workspace: string; key: string } | null>(null);
  const requestKey = selection?.workspace === workspace ? selection.key : undefined;
  const binding = useDispatchPlan(workspace, requestKey);
  const { error, loading, readAt } = binding;
  const view = useMemo(() => {
    const v = binding.view;
    if (!v) return v;
    const observed =
      binding.connected &&
      !binding.stale &&
      (v.capacity
        ? v.capacity.observationMode === 'runtime.v2'
          ? binding.capacityLive
          : binding.live
        : binding.live);
    if (observed) return v;
    return {
      ...v,
      capacity: v.capacity
        ? {
            ...v.capacity,
            ...concealDispatchable(v.capacity, '尚无当前可用的实时观测'),
          }
        : v.capacity,
      starts: concealConfirmedStarts(v.starts, STALE_START_SOURCE),
    };
  }, [binding.view, binding.live, binding.connected, binding.capacityLive, binding.stale]);
  const agents = useMemo(() => {
    const result = workers.map((a) =>
      a.run?.workspace === workspace && a.run.instance === instanceId ? a : { ...a, run: undefined },
    );
    if (runId && instanceId && workspace && !result.some((a) => a.run?.runId === runId)) {
      result.push({ id: '当前工程运行', taskId: null, run: { workspace, instance: instanceId, runId } });
    }
    const qa = view?.independentQA;
    if (qa?.source === 'engineering_run' && qa.sessionId && instanceId && view?.workspace === workspace) {
      result.push({
        id: 'QA · ' + qa.sessionId.slice(0, 10),
        taskId: view.acceptanceTaskId,
        run: { workspace, instance: instanceId, runId: qa.sessionId, role: 'qa' },
      });
    }
    return result;
  }, [workers, workspace, instanceId, runId, view]);
  const observedWorkers = [
    ...agents.map((a) => ({ ...a, key: 'run/' + a.id })),
    ...(view?.attempts ?? []).map((a) => ({
      id: a.agentId,
      key: 'attempt/' + a.id,
      taskId: a.taskId,
      run: a.run,
    })),
  ];
  const versionChoices = binding.versions.length ? binding.versions : view?.plans;
  const observation =
    binding.stale ||
    (binding.live ? '实时推送已连接' : binding.connected ? '等待计划频道订阅确认' : '实时推送未连接');
  return (
    <section
      aria-label="调度总控工作区实况"
      data-plan-version={view?.planSha256 || undefined}
      data-revision={view?.revision ?? undefined}
      data-live={binding.live}
      className="min-h-0 flex-1 overflow-auto bg-[var(--cx-paper)] text-[var(--cx-ink)]"
    >
      <header className="flex flex-wrap items-end justify-between gap-4 border-b border-[var(--cx-line)] px-6 py-5">
        <div>
          <h1 className="mt-1 font-[family-name:var(--cx-font-display)] text-2xl">调度总控</h1>
          <p className="mt-1 break-all text-sm text-[var(--cx-ink-dim)]">{workspace || '工作区未绑定'}</p>
        </div>
        <div className="flex gap-2">
          <button
            type="button"
            className="rounded-md border border-[var(--cx-line-strong)] bg-white px-3 py-2 text-sm"
            onClick={() => void binding.refresh()}
            disabled={!workspace}
          >
            重新读取
          </button>
          <button
            type="button"
            className="rounded-md bg-[var(--cx-teal)] px-3 py-2 text-sm text-white"
            onClick={onOpenEngineering}
          >
            打开工程控制台
          </button>
        </div>
      </header>
      {error && (
        <p
          role="alert"
          className="mx-6 mt-4 rounded-md bg-[var(--cx-red-soft)] px-3 py-2 text-sm text-[var(--cx-red)]"
        >
          {error}
        </p>
      )}
      {binding.stale && (
        <p role="status" className="mx-6 mt-2 text-sm">
          {binding.stale}
        </p>
      )}
      {loading && (
        <p role="status" className="px-6 py-3 text-sm text-[var(--cx-ink-dim)]">
          正在读取计划…
        </p>
      )}
      <div className="min-h-0 px-3 pt-3 md:px-6">
        <DispatchScene
          key={JSON.stringify([workspace, view?.planSha256])}
          view={view}
          agents={agents}
          onOpenAgent={onOpenAgent}
          observation={observation}
        />
      </div>
      <DispatchGoalForm
        key={workspace}
        workspace={workspace}
        onPublished={(key) => {
          if (key === requestKey) void binding.refresh();
          else setSelection({ workspace, key });
        }}
      />
      <div className="grid gap-4 px-6 py-5 lg:grid-cols-[minmax(0,1.4fr)_minmax(16rem,0.6fr)]">
        <section className="space-y-4">
          {view && !view.published && (
            <article className="rounded-lg border border-dashed border-[var(--cx-line-strong)] bg-white px-4 py-5">
              <h2 className="text-base">等待 CE 发布全量计划</h2>
              <p className="mt-2 text-sm text-[var(--cx-ink-dim)]">
                发布前没有可领取的工作。直接工程运行不依赖这份计划。
              </p>
            </article>
          )}
          {versionChoices && versionChoices.length > 1 && (
            <article className="rounded-lg border border-[var(--cx-line)] bg-white px-4 py-4">
              <h2 className="text-base">请选择计划版本</h2>
              <p className="mt-1 text-sm text-[var(--cx-ink-dim)]">
                {view?.planSha256 ? '可领任务只来自当前这一版。' : view?.notice || '有多份计划，请选择一版。'}
              </p>
              <ul className="mt-3 space-y-2">
                {versionChoices.map((plan) => (
                  <li key={plan.planSha256}>
                    <button
                      type="button"
                      aria-pressed={view?.planSha256 === plan.planSha256}
                      className="w-full rounded-md border border-[var(--cx-line)] px-3 py-2 text-left text-sm hover:border-[var(--cx-teal)]"
                      onClick={() => setSelection({ workspace, key: plan.requestKey })}
                    >
                      <span className="font-medium">{plan.project}</span>
                      <span className="mt-1 block font-mono text-xs text-[var(--cx-ink-faint)]">
                        {plan.requestKey} · {plan.planSha256.slice(0, 12)}
                      </span>
                    </button>
                  </li>
                ))}
              </ul>
            </article>
          )}
          <DispatchLedger view={view} />
          {QUESTIONS.map((question) => (
            <article
              key={question.id}
              className="rounded-lg border border-[var(--cx-line)] bg-white px-4 py-4"
            >
              <h2 className="text-base">{question.prompt}</h2>
              <QuestionAnswer id={question.id} view={view} />
            </article>
          ))}
        </section>
        <aside className="space-y-4">
          <article className="rounded-lg border border-[var(--cx-line)] bg-[var(--cx-navy)] px-4 py-4 text-white">
            <h2 className="text-sm text-white/70">计划版本</h2>
            <p className="mt-2 break-all font-mono text-xs">
              {view
                ? view.planSha256 || (versionChoices && versionChoices.length > 1 ? '未选定' : '未发布')
                : '未知'}
            </p>
            <p className="mt-2 text-sm text-white/80">
              {view?.project || (view ? '当前工作区还没有选定的计划' : '这次没有读到计划版本')}
            </p>
            {view?.requestKey && <p className="mt-1 font-mono text-xs text-white/50">{view.requestKey}</p>}
            {view?.published && view.planSha256 && view.requestKey && view.planning.source === 'pm_ce' && (
              <DispatchBatch
                key={view.planSha256}
                workspace={workspace}
                version={view.planSha256}
                requestKey={view.requestKey}
              />
            )}
          </article>
          <article className="rounded-lg border border-[var(--cx-line)] bg-white px-4 py-4">
            <h2 className="text-sm">验收</h2>
            {view?.acceptanceOwner ? (
              <div className="mt-2 space-y-2 text-sm">
                <p>
                  负责人 {view.acceptanceOwner} · {view.acceptanceStatus}
                </p>
                <p>
                  产品结果{' '}
                  {view.productOutcome === 'accepted'
                    ? '已独立接受'
                    : view.productOutcome === 'not_accepted'
                      ? '未接受'
                      : view.productOutcome === 'unverified'
                        ? '独立验收未证'
                        : '未知'}
                </p>
                {view.planOutcome && (
                  <p>
                    计划审核 {view.planOutcome === 'accepted' ? '已通过' : '未通过'} · 来源{' '}
                    {view.independentQA?.source || '未知'}
                  </p>
                )}
                <ul className="space-y-1 text-[var(--cx-ink-dim)]">
                  {view.criteria.map((item) => (
                    <li key={item.id}>
                      {item.id}：{item.statement}
                    </li>
                  ))}
                </ul>
              </div>
            ) : (
              <p className="mt-2 text-sm text-[var(--cx-ink-dim)]">
                {view ? '还没有绑定到某一版计划的验收任务。' : '验收状态未知。'}
              </p>
            )}
          </article>
          <article className="rounded-lg border border-[var(--cx-line)] bg-white px-4 py-4">
            <h2 className="text-sm">名额</h2>
            <p className="mt-2 text-sm">
              {view?.capacity?.scope === 'host_shared_pool'
                ? binding.capacityLive
                  ? '宿主共享池实时观测'
                  : '宿主共享池快照'
                : view?.capacity
                  ? '所选计划的名额观测'
                  : '名额观测未接入'}
            </p>
            {view?.capacity?.observedAt != null && (
              <p className="text-xs text-[var(--cx-ink-faint)]">
                最近观测 {new Date(view.capacity.observedAt * 1000).toISOString()}
              </p>
            )}
            <ul className="mt-2 space-y-1 text-sm">
              {quotaLines(view?.capacity ?? null).map((line) => (
                <li key={line.label}>
                  {line.label} {line.text}
                </li>
              ))}
              {poolLines(view?.capacity ?? null).map((line) => (
                <li key={line.label}>
                  {line.label} {line.text}
                </li>
              ))}
              {subjectLines(view?.capacity ?? null).map((line) => (
                <li key={'subject-' + line.label}>
                  {line.label} {line.text}
                </li>
              ))}
              <li>
                {externalHoldLine(view?.capacity ?? null).label} {externalHoldLine(view?.capacity ?? null).text}
              </li>
              {startLines(view?.starts ?? null).map((line) => (
                <li key={line.label}>
                  {line.label} {line.text}
                </li>
              ))}
            </ul>
            {view?.starts?.budget && (
              <p className="mt-1 text-xs text-[var(--cx-ink-faint)]">{view.starts.budget}</p>
            )}
            <p className="mt-1 text-xs text-[var(--cx-ink-faint)]">
              账户余额读不到时，可派数保持未知。提供商行显示配置并发和本地上界。确认开工数不是可派数，断线后改为未知。
            </p>
          </article>
          <article className="rounded-lg border border-[var(--cx-line)] bg-white px-4 py-4">
            <h2 className="text-sm">执行者</h2>
            {observedWorkers.length ? (
              <ul className="mt-3 space-y-2">
                {observedWorkers.map((worker) => (
                  <li key={worker.key}>
                    <button
                      type="button"
                      className="text-left text-sm text-[var(--cx-teal)] underline"
                      disabled={!worker.run}
                      onClick={() => {
                        if (worker.run) onOpenAgent?.(worker.run);
                      }}
                    >
                      打开 {worker.id} 的工程工作台
                    </button>
                    {worker.taskId && <span className="ml-2 text-xs">{worker.taskId}</span>}
                    <span className="mt-1 block font-mono text-xs text-[var(--cx-ink-faint)]">
                      {worker.run
                        ? [worker.run.instance, worker.run.workspace, worker.run.runId].join(' · ')
                        : '尚无该执行者的运行绑定'}
                    </span>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="mt-2 text-sm text-[var(--cx-ink-dim)]">
                运行身份未知。来源：runtime.v2 没有工程运行。
              </p>
            )}
          </article>
          <article className="rounded-lg border border-[var(--cx-line)] bg-white px-4 py-4">
            <h2 className="text-sm">观测</h2>
            <p className="mt-2 text-sm">{observation}</p>
            <p className="mt-1 text-xs text-[var(--cx-ink-faint)]">
              {readAt ? `这一次读取于 ${readAt}` : '还没有读取'}。断线后不会把旧画面当成新的可派数，也不会当成已确认开工数。
            </p>
          </article>
        </aside>
      </div>
    </section>
  );
}

function QuestionAnswer({ id, view }: { id: string; view: WorkPlanView | null }) {
  if (view?.published && !view.planSha256) {
    // No version is selected, so no task rows from any plan may render.
    if (id === 'ready_today') {
      return (
        <div className="mt-3 space-y-2 text-sm text-[var(--cx-ink-dim)]">
          <p>{view.notice || '请选择计划版本。'}</p>
          <p>没有可领取的任务。</p>
        </div>
      );
    }
    return <p className="mt-3 text-sm text-[var(--cx-ink-dim)]">{view.notice || '请选择计划版本。'}</p>;
  }
  if (!view) {
    if (id === 'remaining_work')
      return <p className="mt-3 text-sm text-[var(--cx-ink-dim)]">客户目标、资料和未完成工作都未知。</p>;
    if (id === 'ready_today') {
      return (
        <div className="mt-3 space-y-2 text-sm text-[var(--cx-ink-dim)]">
          <p>可领任务未知。</p>
          <p>等待关系未知。</p>
        </div>
      );
    }
    return (
      <p className="mt-3 text-sm text-[var(--cx-ink-dim)]">再增加一个 Agent 能提前什么，这次没有读到。</p>
    );
  }
  if (id === 'remaining_work') {
    return (
      <div className="mt-3 space-y-2 text-sm">
        <p>{view.goal || view.notice || '还没有客户目标。'}</p>
        {view.materials.length > 0 && (
          <p className="text-[var(--cx-ink-dim)]">已有资料：{view.materials.join('、')}</p>
        )}
        {view.reverse && (
          <p className="text-[var(--cx-ink-dim)]">
            逆向对照：{view.reverse.reference} · {view.reverse.inputDomain} · {view.reverse.comparison} ·{' '}
            {view.reverse.tolerance} · 反例 {view.reverse.counterexamples.join('、')}
          </p>
        )}
        {view.openQuestions.length > 0 && (
          <ul className="space-y-1">
            {view.openQuestions.map((item) => (
              <li key={item.id}>
                {item.id}：{item.question}
              </li>
            ))}
          </ul>
        )}
        {view.openTasks.length > 0 && (
          <ul className="space-y-1 text-[var(--cx-ink-dim)]">
            {view.openTasks.map((item) => (
              <li key={item.id}>
                未完成 {item.id} · {item.deliverable}
              </li>
            ))}
          </ul>
        )}
      </div>
    );
  }
  if (id === 'ready_today') {
    const blocked = new Map((view.starts?.unmatched ?? []).map((item) => [item.taskId, item.reason]));
    const startable = view.claimable.filter((item) => !blocked.has(item.id));
    const held = view.claimable.filter((item) => blocked.has(item.id));
    return (
      <div className="mt-3 space-y-3 text-sm">
        <div>
          <h3 className="text-xs uppercase tracking-wide text-[var(--cx-ink-faint)]">此刻可领</h3>
          {startable.length === 0 ? (
            <p className="mt-1 text-[var(--cx-ink-dim)]">没有可领取的任务。</p>
          ) : (
            <ul className="mt-1 space-y-1">
              {startable.map((item) => (
                <li key={item.id}>
                  {item.id} · {item.deliverable}
                </li>
              ))}
            </ul>
          )}
        </div>
        <div>
          <h3 className="text-xs uppercase tracking-wide text-[var(--cx-ink-faint)]">在等谁</h3>
          <ul className="mt-1 space-y-1">
            {held.map((item) => (
              <li key={item.id}>
                {item.id} · {item.deliverable} · {blocked.get(item.id)}
              </li>
            ))}
            {view.waiting
              .filter((item) => item.waitingOn.length > 0 || item.status !== 'ready')
              .map((item) => {
                const closeBlock = closeBlockDetail(item);
                return (
                  <li key={item.id}>
                    {item.id} · {statusLabel(item.status)}
                    {closeBlock ? ` · ${closeBlock}` : ''}
                    {item.waitingOn.length > 0 ? ` · 等待 ${item.waitingOn.join('、')}` : ''}
                    {item.holder ? ` · 持有 ${item.holder}` : ''}
                    {item.attemptId
                      ? ` · 尝试 ${item.attemptId} ${view.attempts.some((a) => a.id === item.attemptId && a.run) ? '已绑定工程运行' : '尚未绑定工程运行'}`
                      : ''}
                  </li>
                );
              })}
          </ul>
        </div>
      </div>
    );
  }
  return (
    <div className="mt-3 text-sm">
      <p>{view.earlierDelivery}</p>
      {view.marginalTaskIds.length > 0 && (
        <p className="mt-1 font-mono text-xs text-[var(--cx-ink-faint)]">{view.marginalTaskIds.join('、')}</p>
      )}
    </div>
  );
}
