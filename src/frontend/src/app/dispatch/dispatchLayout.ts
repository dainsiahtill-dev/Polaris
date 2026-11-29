import { graphlib, layout } from '@dagrejs/dagre';
import {
  FAMILIES,
  type DispatchGraph,
  type GraphEdge,
  type GraphNode,
  type ObjectKind,
} from './dispatchGraph';

export const NODE_COLORS: Record<ObjectKind, string> = {
  project: '#a1f0d0',
  goal: '#82dce3',
  plan: '#83beff',
  package: '#92a9da',
  task: '#95d4dd',
  agent: '#69c9ff',
  attempt: '#50b5fc',
  pool: '#b79cf3',
  constraint: '#f0a36b',
  capacity: '#a58bec',
  candidate: '#ffd38c',
  review: '#f5b773',
  event: '#f5a6c0',
  artifact: '#f3deae',
  lease: '#b99fed',
  state: '#e9b4d3',
};
export const KIND_NAMES: Record<ObjectKind, string> = {
  project: '项目',
  goal: '客户目标',
  plan: 'CE 计划',
  package: '工作包',
  task: '任务',
  agent: 'Agent',
  attempt: '执行尝试',
  pool: '配额池',
  constraint: '开工约束',
  capacity: '名额观测',
  candidate: '候选版本',
  review: '独立验收',
  event: '状态变化',
  artifact: '工件',
  lease: '名额分配',
  state: '任务状态',
};
const LEVEL: Record<ObjectKind, number> = {
  project: 0,
  goal: -50,
  plan: -40,
  package: -28,
  task: 0,
  agent: 65,
  attempt: 30,
  pool: -85,
  constraint: -78,
  capacity: -65,
  candidate: 74,
  review: 88,
  event: 42,
  lease: -52,
  artifact: 90,
  state: 55,
};
export const colorFor = (node: GraphNode) =>
  node.kind !== 'task'
    ? NODE_COLORS[node.kind]
    : ({ 已闭合: '#66e5ae', 待审核: '#ffc77d', 执行中: '#53c9ff', 等依赖: '#a3abc8', 待核对: '#ff9b85' }[
        node.status
      ] ?? NODE_COLORS.task);
export interface Position {
  x: number;
  y: number;
  z: number;
}
export interface PositionedNode extends GraphNode, Position {}
export interface RoutedEdge extends GraphEdge {
  points: Position[];
  color: string;
}
export interface SceneLayout {
  nodes: PositionedNode[];
  edges: RoutedEdge[];
}

export function layoutDispatch(graph: DispatchGraph, depth: boolean, portrait: boolean): SceneLayout {
  const d = new graphlib.Graph({ multigraph: true });
  d.setGraph({
    rankdir: portrait ? 'TB' : 'LR',
    ranksep: 68,
    nodesep: 35,
    edgesep: 11,
    marginx: 8,
    marginy: 8,
  });
  d.setDefaultEdgeLabel(() => ({}));
  for (const n of graph.nodes) d.setNode(n.id, { width: 38, height: 24 });
  for (const e of graph.edges) d.setEdge(e.source, e.target, {}, e.id);
  if (!graph.nodes.length) return { nodes: [], edges: [] };
  layout(d);
  const center = d.graph();
  const position = (x: number, y: number, z: number): Position => ({
    x: x - center.width / 2,
    y: center.height / 2 - y,
    z,
  });
  const nodes = graph.nodes.map((n) => {
    const point = d.node(n.id);
    return { ...n, ...position(point.x, point.y, LEVEL[n.kind] * (depth ? 1 : 0.23)) };
  });
  const byId = new Map(nodes.map((n) => [n.id, n]));
  const edges = graph.edges.map((e) => {
    const a = byId.get(e.source)!,
      b = byId.get(e.target)!;
    const bends: { x: number; y: number }[] = d.edge(e.source, e.target, e.id).points;
    const points = [
      a,
      ...bends.map((p, i) => position(p.x, p.y, a.z + ((b.z - a.z) * i) / Math.max(1, bends.length - 1))),
      b,
    ].filter(
      (p, i, all) => !i || Math.hypot(p.x - all[i - 1].x, p.y - all[i - 1].y, p.z - all[i - 1].z) > 0.05,
    );
    return { ...e, points, color: FAMILIES[e.kind][1] };
  });
  return { nodes, edges };
}
