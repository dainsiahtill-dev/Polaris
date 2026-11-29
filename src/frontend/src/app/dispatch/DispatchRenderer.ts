import * as THREE from 'three';
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js';
import { colorFor, KIND_NAMES, type SceneLayout, type PositionedNode } from './dispatchLayout';
import { FAMILIES, type ObjectKind } from './dispatchGraph';

export interface StageContent {
  layout: SceneLayout;
  title: string;
  subtitle: string;
  selected: string;
  depth: boolean;
  motion: boolean;
  empty: string;
}
type Hit = { id: string; x: number; y: number; w: number; h: number };
const V = (x = 0, y = 0, z = 0) => new THREE.Vector3(x, y, z);
const UP = V(0, 1, 0);
function disposeGroup(group: THREE.Group) {
  const geometries = new Set<THREE.BufferGeometry>(),
    materials = new Set<THREE.Material>();
  group.traverse((o) => {
    if (o instanceof THREE.Mesh || o instanceof THREE.LineSegments || o instanceof THREE.Points) {
      geometries.add(o.geometry);
      for (const m of Array.isArray(o.material) ? o.material : [o.material]) materials.add(m);
      if (o instanceof THREE.InstancedMesh) o.dispose();
    }
  });
  geometries.forEach((v) => v.dispose());
  materials.forEach((v) => v.dispose());
  group.clear();
}
function geometry(kind: ObjectKind) {
  if (kind === 'agent' || kind === 'goal' || kind === 'event') return new THREE.OctahedronGeometry(1.12);
  if (kind === 'candidate' || kind === 'package' || kind === 'plan')
    return new THREE.BoxGeometry(1.4, 1.4, 1.1).rotateY(0.28).rotateZ(0.12);
  if (kind === 'review' || kind === 'attempt') return new THREE.DodecahedronGeometry(1);
  return new THREE.CylinderGeometry(0.8, 1, 0.68, kind === 'pool' || kind === 'capacity' ? 16 : 6).rotateX(
    Math.PI / 2,
  );
}
const point = (p: { x: number; y: number; z: number }) => V(p.x, p.y, p.z);
const nodeSize = (n: PositionedNode) =>
  n.kind === 'pool' || n.kind === 'project' || n.kind === 'capacity' ? 13 : n.kind === 'task' ? 10 : 8;
const makeHudTexture = (canvas: HTMLCanvasElement) => {
  const t = new THREE.CanvasTexture(canvas);
  t.colorSpace = THREE.SRGBColorSpace;
  t.generateMipmaps = false;
  t.minFilter = THREE.LinearFilter;
  return t;
};

/** One owned WebGL context for the project. Data and navigation are supplied by the host. */
export class DispatchRenderer {
  private readonly gl: THREE.WebGLRenderer;
  private readonly world = new THREE.Scene();
  private readonly group = new THREE.Group();
  private readonly camera = new THREE.OrthographicCamera(-1, 1, 1, -1, 0.1, 100000);
  private readonly controls: OrbitControls;
  private readonly overlay = new THREE.Scene();
  private readonly overlayCam = new THREE.OrthographicCamera(-1, 1, 1, -1, 0, 2);
  private readonly overlayCanvas = document.createElement('canvas');
  private readonly hud = this.overlayCanvas.getContext('2d')!;
  private readonly hudMaterial: THREE.MeshBasicMaterial;
  private readonly hudPlane = new THREE.PlaneGeometry(2, 2);
  private readonly observer: ResizeObserver;
  private readonly visibility: IntersectionObserver | null;
  private readonly listeners = new AbortController();
  private readonly ray = new THREE.Raycaster();
  private readonly temp = new THREE.Object3D();
  private readonly routes = new Map<string, THREE.Curve<THREE.Vector3>>();
  private readonly picks: THREE.InstancedMesh[] = [];
  private readonly pointers = new Map<number, { x: number; y: number; drag: boolean }>();
  private labels: Hit[] = [];
  private content: StageContent | null = null;
  private pulses: THREE.InstancedMesh | null = null;
  private pulsePaths: THREE.Curve<THREE.Vector3>[] = [];
  private width = 0;
  private height = 0;
  private ratio = 1;
  private plot = { x: 8, y: 52, w: 1, h: 1 };
  private requestId = 0;
  private last = 0;
  private time = 0;
  private dirty = true;
  private visible = true;
  private lost = false;
  private closed = false;

  constructor(
    private canvas: HTMLCanvasElement,
    private pick: (id: string) => void,
    private availability: (available: boolean) => void,
  ) {
    this.gl = new THREE.WebGLRenderer({
      canvas,
      antialias: true,
      preserveDrawingBuffer: true,
      powerPreference: 'high-performance',
    });
    this.gl.autoClear = false;
    this.gl.outputColorSpace = THREE.SRGBColorSpace;
    this.gl.setClearColor(0x081923, 1);
    this.world.add(this.group, new THREE.AmbientLight(0xc6edff, 1.7));
    const sun = new THREE.DirectionalLight(0xdcfff4, 2.2);
    sun.position.set(-220, 280, 500);
    this.world.add(sun);
    this.camera.position.z = 1100;
    this.controls = new OrbitControls(this.camera, canvas);
    this.controls.enableDamping = false;
    this.controls.rotateSpeed = 0.55;
    this.controls.minZoom = 0.18;
    this.controls.maxZoom = 22;
    this.controls.addEventListener('change', this.invalidate);
    this.hudMaterial = new THREE.MeshBasicMaterial({
      map: makeHudTexture(this.overlayCanvas),
      transparent: true,
      depthTest: false,
      depthWrite: false,
      toneMapped: false,
    });
    this.overlayCam.position.z = 1;
    this.overlay.add(new THREE.Mesh(this.hudPlane, this.hudMaterial));
    this.observer = new ResizeObserver(() => this.resize());
    this.observer.observe(canvas);
    this.visibility =
      typeof IntersectionObserver === 'undefined'
        ? null
        : new IntersectionObserver((entries) => {
            this.visible = entries[0]?.isIntersecting ?? true;
            if (this.visible) this.invalidate();
            else this.stop();
          });
    this.visibility?.observe(canvas);
    const { signal } = this.listeners;
    document.addEventListener(
      'visibilitychange',
      () => {
        if (document.hidden) this.stop();
        else this.invalidate();
      },
      { signal },
    );
    canvas.addEventListener(
      'webglcontextlost',
      (e) => {
        e.preventDefault();
        this.markLost();
      },
      { signal },
    );
    canvas.addEventListener(
      'webglcontextrestored',
      () => {
        this.lost = false;
        this.hudMaterial.map!.needsUpdate = true;
        this.gl.setClearColor(0x081923, 1);
        this.resize();
        this.rebuild();
        this.invalidate();
      },
      { signal },
    );
    canvas.addEventListener(
      'pointerdown',
      (e) => {
        this.pointers.set(e.pointerId, { x: e.clientX, y: e.clientY, drag: false });
        if (this.pointers.size > 1) for (const p of this.pointers.values()) p.drag = true;
      },
      { signal },
    );
    canvas.addEventListener('pointercancel', (e) => this.pointers.delete(e.pointerId), { signal });
    canvas.addEventListener(
      'pointerup',
      (e) => {
        const p = this.pointers.get(e.pointerId);
        this.pointers.delete(e.pointerId);
        if (!p || p.drag || e.button !== 0 || Math.hypot(e.clientX - p.x, e.clientY - p.y) > 5 || this.lost)
          return;
        const b = canvas.getBoundingClientRect();
        this.pickAt(e.clientX - b.left, e.clientY - b.top);
      },
      { signal },
    );
    this.resize();
  }
  set(content: StageContent, fit: boolean) {
    this.content = content;
    if (!this.lost) {
      this.rebuild();
      if (fit) this.fit();
      this.invalidate();
    }
  }
  private markLost() {
    if (!this.lost) {
      this.lost = true;
      this.stop();
      this.availability(false);
    }
  }
  private resize() {
    if (this.closed || this.lost) return;
    const { width, height } = this.canvas.getBoundingClientRect();
    const w = Math.round(width),
      h = Math.round(height),
      ratio = Math.min(window.devicePixelRatio || 1, 1.6);
    if (!w || !h || (w === this.width && h === this.height && ratio === this.ratio)) return;
    this.width = w;
    this.height = h;
    this.ratio = ratio;
    this.plot = { x: 8, y: 55, w: Math.max(1, w - 16), h: Math.max(1, h - 80) };
    this.overlayCanvas.width = Math.round(w * ratio);
    this.overlayCanvas.height = Math.round(h * ratio);
    const old = this.hudMaterial.map!;
    this.hudMaterial.map = makeHudTexture(this.overlayCanvas);
    old.dispose();
    this.fit();
    this.invalidate();
  }
  fit() {
    if (!this.content || !this.width) return;
    const nodes = this.content.layout.nodes,
      bounds = new THREE.Box3();
    nodes.forEach((n) => bounds.expandByPoint(point(n)));
    if (bounds.isEmpty()) bounds.set(V(-80, -45, -5), V(80, 45, 5));
    const center = bounds.getCenter(V()),
      dir = this.content.depth ? V(430, -320, 1000) : V(65, -165, 1200);
    const outward = dir.clone().normalize(),
      right = UP.clone().cross(outward).normalize(),
      up = outward.clone().cross(right);
    let sx = 0,
      sy = 0;
    for (const n of nodes) {
      const d = point(n).sub(center);
      sx = Math.max(sx, Math.abs(d.dot(right)));
      sy = Math.max(sy, Math.abs(d.dot(up)));
    }
    const aspect = this.plot.w / this.plot.h,
      half = Math.max(49, sy + 37, (sx + 48) / aspect);
    this.camera.left = -half * aspect;
    this.camera.right = half * aspect;
    this.camera.top = half;
    this.camera.bottom = -half;
    this.camera.zoom = 1;
    this.camera.position.copy(center).add(dir);
    this.controls.target.copy(center);
    this.camera.updateProjectionMatrix();
    this.controls.update();
    this.invalidate();
  }
  zoom(factor: number) {
    this.camera.zoom = THREE.MathUtils.clamp(this.camera.zoom * factor, 0.18, 22);
    this.camera.updateProjectionMatrix();
    this.invalidate();
  }
  private rebuild() {
    const data = this.content;
    if (!data) return;
    disposeGroup(this.group);
    this.routes.clear();
    this.picks.length = 0;
    this.pulsePaths = [];
    this.pulses = null;
    const { nodes, edges } = data.layout,
      byShape = new Map<ObjectKind, PositionedNode[]>();
    for (const n of nodes) {
      const list = byShape.get(n.kind);
      if (list) list.push(n);
      else byShape.set(n.kind, [n]);
    }
    const bounds = new THREE.Box3();
    nodes.forEach((n) => bounds.expandByPoint(point(n)));
    const grid = new THREE.GridHelper(
      Math.max(600, bounds.isEmpty() ? 600 : bounds.getSize(V()).length() + 200),
      30,
      0x315966,
      0x193a47,
    );
    grid.rotation.x = Math.PI / 2;
    grid.position.z = (bounds.isEmpty() ? 0 : bounds.min.z) - 44;
    this.group.add(grid);
    for (const [kind, rows] of byShape) {
      const mesh = new THREE.InstancedMesh(
        geometry(kind),
        new THREE.MeshStandardMaterial({ color: 0xffffff, metalness: 0.38, roughness: 0.32 }),
        rows.length,
      );
      mesh.userData.ids = rows.map((n) => n.id);
      rows.forEach((n, i) => {
        this.temp.position.copy(point(n));
        this.temp.rotation.set(0.24, -0.32, 0.1);
        this.temp.scale.setScalar(nodeSize(n));
        this.temp.updateMatrix();
        mesh.setMatrixAt(i, this.temp.matrix);
        mesh.setColorAt(i, new THREE.Color(colorFor(n)));
        if (n.id === data.selected || n.kind === 'pool') {
          const radius = nodeSize(n) * 1.65;
          const ring = new THREE.Mesh(
            new THREE.TorusGeometry(radius, 0.65, 5, 48),
            new THREE.MeshBasicMaterial({ color: colorFor(n) }),
          );
          ring.position.copy(point(n));
          ring.rotation.x = 0.3;
          this.group.add(ring);
          if (n.slots?.available) {
            const arc = new THREE.Mesh(
              new THREE.TorusGeometry(radius, 1.5, 6, 48, (Math.PI * 2 * n.slots.available) / n.slots.limit),
              new THREE.MeshBasicMaterial({ color: 0x72eda9 }),
            );
            arc.rotation.z = Math.PI / 2;
            ring.add(arc);
          }
        }
      });
      mesh.computeBoundingSphere();
      this.picks.push(mesh);
      this.group.add(mesh);
    }
    const xyz: number[] = [],
      colors: number[] = [];
    const arrows = new THREE.InstancedMesh(
      new THREE.ConeGeometry(1, 2.7, 6),
      new THREE.MeshBasicMaterial(),
      edges.length,
    );
    edges.forEach((e, i) => {
      const points = e.points.map(point);
      const curve: THREE.Curve<THREE.Vector3> =
        points.length > 2
          ? new THREE.CatmullRomCurve3(points, false, 'centripetal')
          : new THREE.LineCurve3(points[0], points[points.length - 1]);
      this.routes.set(e.id, curve);
      const hot = [e.source, e.target, e.id].includes(data.selected),
        col = new THREE.Color(e.color).multiplyScalar(hot ? 1 : 0.65);
      const samples = curve.getSpacedPoints(Math.min(70, Math.max(22, points.length * 4)));
      for (let j = 1; j < samples.length; j++) {
        const a = samples[j - 1],
          b = samples[j];
        xyz.push(a.x, a.y, a.z, b.x, b.y, b.z);
        colors.push(col.r, col.g, col.b, col.r, col.g, col.b);
      }
      this.temp.position.copy(curve.getPointAt(0.68));
      this.temp.quaternion.setFromUnitVectors(UP, curve.getTangentAt(0.68).normalize());
      this.temp.scale.setScalar(hot ? 3.8 : 2.6);
      this.temp.updateMatrix();
      arrows.setMatrixAt(i, this.temp.matrix);
      arrows.setColorAt(i, col);
      if (hot) {
        this.pulsePaths.push(curve);
        const tube = new THREE.Mesh(
          new THREE.TubeGeometry(curve, 24, 0.75, 4, false),
          new THREE.MeshBasicMaterial({ color: col, transparent: true, opacity: 0.72, depthWrite: false }),
        );
        this.group.add(tube);
      }
    });
    arrows.computeBoundingSphere();
    this.group.add(arrows);
    const lines = new THREE.BufferGeometry();
    lines.setAttribute('position', new THREE.Float32BufferAttribute(xyz, 3));
    lines.setAttribute('color', new THREE.Float32BufferAttribute(colors, 3));
    this.group.add(new THREE.LineSegments(lines, new THREE.LineBasicMaterial({ vertexColors: true })));
    if (this.pulsePaths.length) {
      this.pulses = new THREE.InstancedMesh(
        new THREE.OctahedronGeometry(2.25),
        new THREE.MeshBasicMaterial({ color: 0xe2fff5 }),
        this.pulsePaths.length,
      );
      this.pulses.frustumCulled = false;
      this.group.add(this.pulses);
    }
  }
  private projected(v: THREE.Vector3) {
    const p = v.clone().project(this.camera),
      r = this.plot;
    return { x: r.x + ((1 + p.x) * r.w) / 2, y: r.y + ((1 - p.y) * r.h) / 2 };
  }
  private pickAt(x: number, y: number) {
    const data = this.content;
    if (!data) return;
    const p = this.plot;
    if (y < p.y || y > p.y + p.h) return;
    this.ray.setFromCamera(
      new THREE.Vector2(((x - p.x) / p.w) * 2 - 1, 1 - ((y - p.y) / p.h) * 2),
      this.camera,
    );
    const hit = this.ray.intersectObjects(this.picks, false)[0];
    if (hit?.instanceId != null) {
      this.pick(hit.object.userData.ids[hit.instanceId]);
      return;
    }
    const label = this.labels.find((b) => x >= b.x && x <= b.x + b.w && y >= b.y && y <= b.y + b.h);
    if (label) {
      this.pick(label.id);
      return;
    }
    let closest = '',
      distance = 7;
    for (const [id, curve] of this.routes) {
      let a = this.projected(curve.getPointAt(0));
      for (let i = 1; i <= 25; i++) {
        const b = this.projected(curve.getPointAt(i / 25)),
          dx = b.x - a.x,
          dy = b.y - a.y;
        const t = THREE.MathUtils.clamp(((x - a.x) * dx + (y - a.y) * dy) / (dx * dx + dy * dy || 1), 0, 1);
        const d = Math.hypot(x - a.x - t * dx, y - a.y - t * dy);
        if (d < distance) {
          closest = id;
          distance = d;
        }
        a = b;
      }
    }
    if (closest) this.pick(closest);
  }
  private drawHud() {
    const data = this.content;
    if (!data) return;
    const c = this.hud,
      w = this.width,
      h = this.height,
      ratio = this.ratio;
    c.setTransform(ratio, 0, 0, ratio, 0, 0);
    c.clearRect(0, 0, w, h);
    c.textBaseline = 'middle';
    const wash = c.createLinearGradient(0, 0, w, 0);
    wash.addColorStop(0, '#12323e');
    wash.addColorStop(1, '#0b1d2b');
    c.fillStyle = wash;
    c.fillRect(0, 0, w, 49);
    c.fillStyle = '#e6f7f5';
    c.font = '600 19px system-ui';
    c.fillText(data.title, 14, 17, w - 28);
    c.fillStyle = '#b4cbd1';
    c.font = '12px system-ui';
    c.fillText(data.subtitle, 14, 37, w - 28);
    if (!data.layout.nodes.length) {
      c.fillStyle = '#afc5ce';
      c.textAlign = 'center';
      c.fillText(data.empty, w / 2, h / 2, w - 22);
      c.textAlign = 'left';
    }
    const occupied: Hit[] = [];
    const related = new Set(
      data.layout.edges
        .filter((e) => [e.source, e.target, e.id].includes(data.selected))
        .flatMap((e) => [e.source, e.target]),
    );
    const rank = (n: PositionedNode) =>
      n.id === data.selected ? 100 : related.has(n.id) ? 20 : n.kind === 'task' ? 5 : 0;
    for (const n of [...data.layout.nodes].sort((a, b) => rank(b) - rank(a))) {
      if (occupied.length >= (w < 550 ? 13 : 34)) break;
      const p = this.projected(point(n)),
        sel = n.id === data.selected;
      const name = Array.from(n.title).slice(0, 20).join('') + (Array.from(n.title).length > 20 ? '…' : '');
      const quotaLabel = n.slots?.kind === 'upper_bound' ? '本地上界' : '可派';
      const title = n.slots ? name + ' · ' + quotaLabel + ' ' + n.slots.available + '/' + n.slots.limit : name;
      c.font = (sel ? '600 14px' : '12px') + ' system-ui';
      const bw = c.measureText(title).width + 10,
        bh = sel ? 34 : 20;
      for (const [dx, dy] of [
        [9, -bh + 2],
        [9, 4],
        [-bw - 8, -bh + 1],
        [-bw / 2, 13],
      ]) {
        const bx = p.x + dx,
          by = p.y + dy,
          box = { id: n.id, x: bx, y: by, w: bw, h: bh };
        if (
          bx < 5 ||
          bx + bw > w - 5 ||
          by < this.plot.y ||
          by + bh > h - 25 ||
          occupied.some(
            (a) => bx < a.x + a.w + 2 && bx + bw > a.x - 2 && by < a.y + a.h + 2 && by + bh > a.y - 2,
          )
        )
          continue;
        c.fillStyle = sel ? '#10313c' : 'rgba(7,24,34,.86)';
        c.fillRect(bx, by, bw, bh);
        if (sel) {
          c.strokeStyle = colorFor(n);
          c.strokeRect(bx, by, bw, bh);
        }
        c.fillStyle = '#e2eff2';
        c.fillText(title, bx + 5, by + 10);
        if (sel) {
          c.font = '11px system-ui';
          c.fillStyle = colorFor(n);
          c.fillText(n.status, bx + 5, by + 25, bw - 9);
        }
        occupied.push(box);
        break;
      }
    }
    this.labels = occupied;
    let x = 10;
    c.font = '11px system-ui';
    for (const key of new Set(data.layout.edges.map((e) => e.kind))) {
      const [name, col] = FAMILIES[key],
        sz = c.measureText(name).width + 24;
      if (x + sz > w) break;
      c.fillStyle = col;
      c.fillRect(x, h - 13, 11, 2);
      c.fillStyle = '#abc3cb';
      c.fillText(name, x + 14, h - 12);
      x += sz;
    }
    this.hudTextureDirty();
  }
  private hudTextureDirty() {
    if (this.hudMaterial.map) this.hudMaterial.map.needsUpdate = true;
  }
  private invalidate = () => {
    this.dirty = true;
    this.request();
  };
  private request() {
    if (
      this.requestId ||
      this.closed ||
      this.lost ||
      !this.visible ||
      document.hidden ||
      !this.content ||
      !this.width
    )
      return;
    this.requestId = requestAnimationFrame((ms) => {
      this.requestId = 0;
      if (this.closed || this.lost || !this.visible || document.hidden || !this.content) return;
      const gl = this.gl.getContext();
      if (gl.isContextLost()) {
        this.markLost();
        return;
      }
      if (!this.dirty && ms - this.last < 40) {
        this.request();
        return;
      }
      this.time += this.last ? Math.min(0.12, (ms - this.last) / 1000) : 0;
      this.last = ms;
      if (this.pulses) {
        this.pulses.visible = this.content.motion;
        this.pulsePaths.forEach((c, i) => {
          this.temp.position.copy(
            c.getPointAt(((this.time * 27) / Math.max(15, c.getLength()) + i * 0.29) % 1),
          );
          this.temp.rotation.set(0, 0, 0);
          this.temp.scale.setScalar(1);
          this.temp.updateMatrix();
          this.pulses!.setMatrixAt(i, this.temp.matrix);
        });
        this.pulses.instanceMatrix.needsUpdate = true;
      }
      const r = this.gl,
        p = this.plot,
        w = this.width,
        h = this.height;
      if (r.getPixelRatio() !== this.ratio) r.setPixelRatio(this.ratio);
      if (
        this.canvas.width !== Math.floor(w * this.ratio) ||
        this.canvas.height !== Math.floor(h * this.ratio)
      )
        r.setSize(w, h, false);
      try {
        r.setScissorTest(false);
        r.setViewport(0, 0, w, h);
        r.clear();
        r.setViewport(p.x, h - p.y - p.h, p.w, p.h);
        r.setScissor(p.x, h - p.y - p.h, p.w, p.h);
        r.setScissorTest(true);
        r.render(this.world, this.camera);
        r.setScissorTest(false);
        r.setViewport(0, 0, w, h);
        r.clearDepth();
        if (this.dirty) {
          this.drawHud();
          this.dirty = false;
        }
        r.render(this.overlay, this.overlayCam);
      } catch (err) {
        if (!gl.isContextLost()) throw err;
        this.markLost();
        return;
      }
      if (gl.isContextLost()) {
        this.markLost();
        return;
      }
      this.canvas.dataset.rendered = 'true';
      this.canvas.dataset.objects = String(this.content.layout.nodes.length);
      this.canvas.dataset.relations = String(this.content.layout.edges.length);
      this.availability(true);
      if (this.content.motion && this.pulsePaths.length) this.request();
    });
  }
  private stop() {
    if (this.requestId) cancelAnimationFrame(this.requestId);
    this.requestId = 0;
    this.last = 0;
  }
  dispose() {
    this.closed = true;
    this.stop();
    this.listeners.abort();
    this.observer.disconnect();
    this.visibility?.disconnect();
    this.controls.removeEventListener('change', this.invalidate);
    this.controls.dispose();
    disposeGroup(this.group);
    this.hudMaterial.map?.dispose();
    this.hudMaterial.dispose();
    this.hudPlane.dispose();
    this.gl.dispose();
    this.gl.forceContextLoss();
    this.world.clear();
    this.overlay.clear();
  }
}
