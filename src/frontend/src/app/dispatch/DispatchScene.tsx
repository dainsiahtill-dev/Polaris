import { useEffect, useMemo, useState } from 'react';
import { DispatchStage } from './DispatchStage';
import {
  buildDispatchGraph,
  FAMILIES,
  oneHop,
  runningAttempts,
  SCENES,
  taskDisplayStatus,
  type DispatchAgent,
  type DispatchGraph,
  type DispatchIdentity,
  type DispatchSceneName,
  type RelationKind,
} from './dispatchGraph';
import { KIND_NAMES, layoutDispatch } from './dispatchLayout';
import type { WorkPlanView } from './workPlan';
import './dispatchScene.css';

const familyKeys = Object.keys(FAMILIES) as RelationKind[];
const sceneNames = Object.keys(SCENES) as DispatchSceneName[];
const MAX_OBJECTS = 200;
const MAX_EDGES = 900;

function windowed(graph: DispatchGraph, selected: string): DispatchGraph {
  if (graph.nodes.length <= MAX_OBJECTS && graph.edges.length <= MAX_EDGES) return graph;
  const adjacent = oneHop(graph, selected);
  const ids = new Set<string>();
  const edge = graph.edges.find((e) => e.id === selected);
  if (edge) {
    ids.add(edge.source);
    ids.add(edge.target);
  } else if (graph.nodes.some((n) => n.id === selected)) ids.add(selected);
  for (const list of [adjacent.nodes, graph.nodes]) {
    for (const node of list) {
      if (ids.size >= MAX_OBJECTS) break;
      ids.add(node.id);
    }
  }
  const edges = graph.edges.filter((e) => ids.has(e.source) && ids.has(e.target));
  if (edge) {
    const index = edges.indexOf(edge);
    if (index >= 0) edges.unshift(...edges.splice(index, 1));
  }
  return { nodes: graph.nodes.filter((n) => ids.has(n.id)), edges: edges.slice(0, MAX_EDGES) };
}

export function DispatchScene({
  view,
  agents,
  onOpenAgent,
  observation,
}: {
  view: WorkPlanView | null;
  agents: readonly DispatchAgent[];
  onOpenAgent?: (run: DispatchIdentity) => void;
  observation: string;
}) {
  const [scene, setScene] = useState<DispatchSceneName>('overview');
  const [selection, setSelection] = useState('');
  const [query, setQuery] = useState('');
  const [task, setTask] = useState('');
  const [attempt, setAttempt] = useState('');
  const [status, setStatus] = useState('');
  const [near, setNear] = useState(false);
  const [depth, setDepth] = useState(false);
  const [motion, setMotion] = useState(
    () => !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches,
  );
  const [portrait, setPortrait] = useState(() => window.innerWidth < 650);
  const [layers, setLayers] = useState(new Set(familyKeys));
  useEffect(() => {
    const media = window.matchMedia?.('(max-width: 650px)');
    const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)');
    const resize = () => setPortrait(Boolean(media?.matches));
    const calm = () => {
      if (reduced?.matches) setMotion(false);
    };
    media?.addEventListener?.('change', resize);
    reduced?.addEventListener?.('change', calm);
    return () => {
      media?.removeEventListener?.('change', resize);
      reduced?.removeEventListener?.('change', calm);
    };
  }, []);
  const counts = new Map<string, number>();
  const running = runningAttempts(view);
  for (const t of view?.tasks ?? []) {
    const name = taskDisplayStatus(t, running);
    counts.set(name, (counts.get(name) ?? 0) + 1);
  }
  const taskChoices = (view?.tasks ?? []).filter(
    (t) => !counts.has(status) || taskDisplayStatus(t, running) === status,
  );
  const focusedTask =
    scene === 'task' && taskChoices.length
      ? (taskChoices.find((t) => t.id === task)?.id ??
        taskChoices.find((t) => t.attemptId)?.id ??
        taskChoices[0].id)
      : undefined;
  const focusedAttempt =
    scene === 'events' && view?.attempts.some((a) => a.id === attempt) ? attempt : undefined;
  const all = useMemo(
    () => buildDispatchGraph(view, scene, agents, { task: focusedTask, attempt: focusedAttempt }),
    [view, scene, agents, focusedTask, focusedAttempt],
  );
  const active = useMemo(
    () => ({ nodes: all.nodes, edges: all.edges.filter((e) => layers.has(e.kind)) }),
    [all, layers],
  );
  const term = query.trim().toLocaleLowerCase();
  const choices = useMemo(() => {
    const out: { id: string; label: string }[] = [];
    const nodes = new Map(all.nodes.map((n) => [n.id, n]));
    const match = (text: string) => !term || text.toLocaleLowerCase().includes(term);
    for (const n of active.nodes) {
      const label = KIND_NAMES[n.kind] + ' · ' + n.title;
      if (match([n.id, label, n.status, ...n.facts.map((f) => f[1])].join(' ')))
        out.push({ id: n.id, label });
    }
    for (const e of active.edges) {
      const label = e.label + ' · ' + nodes.get(e.source)?.title + ' → ' + nodes.get(e.target)?.title;
      if (match(label)) out.push({ id: e.id, label });
    }
    return out;
  }, [active, all, term]);
  const sequence = useMemo(
    () =>
      all.nodes.filter((n) => n.kind === 'event').sort((a, b) => (a.observedAt ?? 0) - (b.observedAt ?? 0)),
    [all],
  );
  const defaultSelection = focusedTask
    ? 'task:' + encodeURIComponent(focusedTask)
    : scene === 'events'
      ? (sequence[0]?.id ?? '')
      : '';
  const selected = choices.some((x) => x.id === selection)
    ? selection
    : choices.some((x) => x.id === defaultSelection)
      ? defaultSelection
      : (choices[0]?.id ?? '');
  const subject = all.nodes.find((n) => n.id === selected),
    link = all.edges.find((e) => e.id === selected);
  const neighbors = useMemo(() => oneHop(active, selected), [active, selected]);
  const shown = useMemo(() => {
    if (term && !choices.length) return { nodes: [], edges: [] };
    return windowed(near || term ? neighbors : active, selected);
  }, [active, neighbors, near, term, choices.length, selected]);
  const layout = useMemo(() => layoutDispatch(shown, depth, portrait), [shown, depth, portrait]);
  const title = scene === 'overview' ? view?.project || '项目总览' : SCENES[scene];
  const empty = !view
    ? '计划状态未知'
    : !view.published
      ? '等待 CE 发布全量计划'
      : !view.planSha256
        ? '请选择计划版本'
        : term
          ? '没有匹配的对象'
          : '当前版本没有这类观测';
  const subtitle =
    shown.nodes.length +
    ' / ' +
    all.nodes.length +
    ' 个对象 · ' +
    shown.edges.length +
    ' / ' +
    all.edges.length +
    ' 条关系 · ' +
    observation;
  const position = sequence.findIndex((n) => n.id === selected);
  const content = useMemo(
    () => ({ layout, title, subtitle, selected, depth, motion, empty }),
    [layout, title, subtitle, selected, depth, motion, empty],
  );
  const [relationPage, setRelationPage] = useState(0);
  const page = Math.min(relationPage, Math.max(0, Math.ceil(neighbors.edges.length / 6) - 1));
  const names = new Map(all.nodes.map((n) => [n.id, n.title]));
  function select(id: string, open = false) {
    if (!id) return;
    setQuery('');
    setSelection(id);
    setRelationPage(0);
    const n = all.nodes.find((item) => item.id === id);
    if (open && n?.run) onOpenAgent?.(n.run);
  }
  function changeScene(next: DispatchSceneName) {
    setScene(next);
    setSelection('');
    setQuery('');
    setNear(false);
    setRelationPage(0);
  }
  return (
    <section className="dispatch-scene" aria-label="工作区三维调度控制台">
      <div className="dispatch-brand">
        <strong>Polaris</strong>
        <span>调度控制台</span>
        <small>当前工作区</small>
      </div>
      <nav aria-label="三维场景" className="dispatch-scenes">
        {sceneNames.map((k) => (
          <button
            type="button"
            key={k}
            aria-current={k === scene ? 'page' : undefined}
            onClick={() => changeScene(k)}
          >
            {SCENES[k]}
          </button>
        ))}
      </nav>
      <div className="dispatch-tools">
        {(scene === 'overview' || scene === 'task') && counts.size > 0 && (
          <label>
            任务状态
            <select
              value={scene === 'task' && counts.has(status) ? status : ''}
              onChange={(e) => {
                setStatus(e.target.value);
                changeScene('task');
              }}
            >
              <option value="">全部（{view!.tasks.length}）</option>
              {[...counts].map(([name, total]) => (
                <option key={name} value={name}>
                  {name}（{total}）
                </option>
              ))}
            </select>
          </label>
        )}
        {scene === 'task' && !!view?.tasks.length && (
          <label>
            查看任务
            <select
              value={focusedTask}
              onChange={(e) => {
                setTask(e.target.value);
                setSelection('');
                setQuery('');
              }}
            >
              {taskChoices.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.id} · {t.deliverable}
                </option>
              ))}
            </select>
          </label>
        )}
        {scene === 'events' && !!view?.attempts.length && (
          <label>
            执行尝试
            <select
              value={focusedAttempt ?? ''}
              onChange={(e) => {
                setAttempt(e.target.value);
                setSelection('');
                setQuery('');
              }}
            >
              <option value="">所有尝试</option>
              {view.attempts.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.taskId} · {a.agentId} · {a.id}
                </option>
              ))}
            </select>
          </label>
        )}
        <label>
          查找
          <input
            type="search"
            value={query}
            maxLength={120}
            placeholder="名称、编号或状态"
            onChange={(e) => {
              setQuery(e.target.value);
              setRelationPage(0);
            }}
          />
        </label>
        <label>
          对象或连线
          <select
            aria-label="定位对象或关系线"
            value={selected}
            disabled={!choices.length}
            onChange={(e) => select(e.target.value)}
          >
            {!choices.length && <option value="">无匹配对象</option>}
            {choices.slice(0, 250).map((c) => (
              <option key={c.id} value={c.id}>
                {c.label}
              </option>
            ))}
            {choices.findIndex((c) => c.id === selected) >= 250 && (
              <option value={selected}>{choices.find((c) => c.id === selected)?.label}</option>
            )}
          </select>
        </label>
        <details>
          <summary>关系层</summary>
          <div className="dispatch-layers">
            {familyKeys.map((k) => (
              <label key={k}>
                <input
                  type="checkbox"
                  checked={layers.has(k)}
                  onChange={() =>
                    setLayers((old) => {
                      const next = new Set(old);
                      if (next.has(k)) next.delete(k);
                      else next.add(k);
                      return next;
                    })
                  }
                />
                {FAMILIES[k][0]}
              </label>
            ))}
          </div>
        </details>
        <button type="button" aria-pressed={near} onClick={() => setNear(!near)}>
          仅看一跳
        </button>
        <button type="button" aria-pressed={depth} onClick={() => setDepth(!depth)}>
          空间分层
        </button>
        <button type="button" aria-pressed={motion} onClick={() => setMotion(!motion)}>
          {motion ? '暂停流光' : '启用流光'}
        </button>
      </div>
      {scene === 'events' && sequence.length > 0 && (
        <div className="dispatch-tools" aria-label="回放控制">
          <button type="button" disabled={position <= 0} onClick={() => select(sequence[position - 1].id)}>
            上一步
          </button>
          <label>
            回放位置
            <input
              type="range"
              min={0}
              max={sequence.length - 1}
              value={Math.max(0, position)}
              onChange={(e) => select(sequence[Number(e.target.value)].id)}
            />
          </label>
          <span>{position < 0 ? '未选事件' : position + 1 + ' / ' + sequence.length}</span>
          <button
            type="button"
            disabled={position >= sequence.length - 1}
            onClick={() => select(sequence[position + 1].id)}
          >
            下一步
          </button>
        </div>
      )}
      <div className="dispatch-surface">
        <DispatchStage
          content={content}
          cameraKey={JSON.stringify([
            scene,
            view?.planSha256,
            depth,
            portrait,
            near ? selected : null,
            term,
            focusedTask,
            focusedAttempt,
          ])}
          onPick={(id) => select(id, true)}
        />
        <aside aria-label="选中对象详情" className="dispatch-inspector">
          <small>{link ? '有向关系' : subject ? KIND_NAMES[subject.kind] : '工作区'}</small>
          <h2>{link?.label ?? subject?.title ?? '等待观测'}</h2>
          <p>{link ? FAMILIES[link.kind][0] : (subject?.status ?? empty)}</p>
          {subject && (
            <dl>
              {subject.facts.map(([k, v]) => (
                <div key={k}>
                  <dt>{k}</dt>
                  <dd>{v}</dd>
                </div>
              ))}
            </dl>
          )}
          {subject?.kind === 'agent' &&
            (subject.run ? (
              <button type="button" onClick={() => onOpenAgent?.(subject.run!)}>
                进入此 Agent 的工程工作台
              </button>
            ) : (
              <p>尚无该 Agent 的实例、工作区和工程运行绑定。</p>
            ))}
          {link && (
            <div className="dispatch-related">
              <button type="button" onClick={() => select(link.source)}>
                来源 · {names.get(link.source)}
              </button>
              <button type="button" onClick={() => select(link.target)}>
                目标 · {names.get(link.target)}
              </button>
            </div>
          )}
          {subject && neighbors.edges.length > 0 && (
            <div className="dispatch-related">
              <h3>关联 {neighbors.edges.length}</h3>
              {neighbors.edges.slice(page * 6, (page + 1) * 6).map((e) => (
                <button type="button" key={e.id} onClick={() => select(e.id)}>
                  {e.source === selected ? '→ ' : '← '}
                  {e.label} · {names.get(e.source === selected ? e.target : e.source)}
                </button>
              ))}
              {neighbors.edges.length > 6 && (
                <button
                  type="button"
                  onClick={() => setRelationPage((page + 1) % Math.ceil(neighbors.edges.length / 6))}
                >
                  下一组关联
                </button>
              )}
            </div>
          )}
        </aside>
      </div>
    </section>
  );
}
