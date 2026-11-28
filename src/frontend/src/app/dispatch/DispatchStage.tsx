import { useEffect, useRef, useState } from 'react';
import type { DispatchRenderer, StageContent } from './DispatchRenderer';

/** The renderer is loaded only for the live console and releases its context when the page unmounts. */
export function DispatchStage({
  content,
  cameraKey,
  onPick,
}: {
  content: StageContent;
  cameraKey: string;
  onPick: (id: string) => void;
}) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const renderer = useRef<DispatchRenderer | null>(null);
  const latest = useRef({ content, onPick, cameraKey });
  latest.current = { content, onPick, cameraKey };
  const previousCamera = useRef(cameraKey);
  const [available, setAvailable] = useState<boolean | null>(null);
  useEffect(() => {
    let closed = false;
    if (!canvas.current || typeof WebGL2RenderingContext === 'undefined') {
      setAvailable(false);
      return undefined;
    }
    void import('./DispatchRenderer')
      .then(({ DispatchRenderer: Renderer }) => {
        if (closed || !canvas.current) return;
        const r = new Renderer(
          canvas.current,
          (id) => latest.current.onPick(id),
          (ok) => {
            if (!closed) setAvailable(ok);
          },
        );
        renderer.current = r;
        r.set(latest.current.content, true);
      })
      .catch(() => {
        if (!closed) setAvailable(false);
      });
    return () => {
      closed = true;
      renderer.current?.dispose();
      renderer.current = null;
    };
  }, []);
  useEffect(() => {
    renderer.current?.set(content, previousCamera.current !== cameraKey);
    previousCamera.current = cameraKey;
  }, [content, cameraKey]);
  return (
    <div className="dispatch-stage">
      <canvas
        ref={canvas}
        data-testid="dispatch-stage"
        aria-label="调度总控三维任务"
        data-available={available ?? 'loading'}
      />
      {available === false && (
        <p role="status" className="dispatch-render-warning">
          WebGL 当前不可用。对象、关系和工作区记录可继续查看。
        </p>
      )}
      <div className="dispatch-camera">
        <span>拖动旋转 · 滚轮或双指缩放 · 点选节点和连线</span>
        <div>
          <button
            type="button"
            aria-label="缩小视图"
            disabled={!available}
            onClick={() => renderer.current?.zoom(0.8)}
          >
            −
          </button>
          <button
            type="button"
            aria-label="放大视图"
            disabled={!available}
            onClick={() => renderer.current?.zoom(1.25)}
          >
            ＋
          </button>
          <button type="button" disabled={!available} onClick={() => renderer.current?.fit()}>
            全景复位
          </button>
        </div>
      </div>
    </div>
  );
}
