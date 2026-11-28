import { useEffect, useLayoutEffect, useRef, useState } from 'react';

const referenceRoot = `${import.meta.env.BASE_URL}dispatch-reference/`;
const originalSize = 730189;
const originalSha256 = 'df381c1b23c0d2b4cab6c4f8481128949b3f3f2fdc2eaef10b2922720ff3b04b';
const mismatch = { kind: 'error', message: '预览文件与原版不匹配。请选择原版 preview.html。' } as const;

type Preview =
  | { kind: 'loading' | 'missing' }
  | { kind: 'error'; message: string }
  | { kind: 'ready'; html: string };

async function readReference(file: File | null, signal: AbortSignal): Promise<Preview> {
  let bytes: ArrayBuffer;
  if (file) {
    if (file.size !== originalSize) return mismatch;
    bytes = await file.arrayBuffer();
  } else {
    const response = await fetch(`${referenceRoot}preview.html.txt`, {
      signal,
      credentials: 'omit',
      referrerPolicy: 'no-referrer',
      redirect: 'error',
    });
    if (response.status === 404) return { kind: 'missing' };
    if (!response.ok) return { kind: 'error', message: `预览文件读取失败（HTTP ${response.status}）。` };
    // Some static hosts return the SPA entry for an absent public file.
    if (response.headers.get('content-type')?.toLowerCase().startsWith('text/html'))
      return { kind: 'missing' };
    bytes = await response.arrayBuffer();
  }
  if (bytes.byteLength !== originalSize) return mismatch;
  if (!window.crypto?.subtle)
    return { kind: 'error', message: '请通过 HTTPS 或 localhost 打开此页面，以校验原版文件。' };
  const hash = new Uint8Array(await window.crypto.subtle.digest('SHA-256', bytes));
  const fingerprint = Array.from(hash, (byte) => byte.toString(16).padStart(2, '0')).join('');
  if (fingerprint !== originalSha256) return mismatch;
  return { kind: 'ready', html: new TextDecoder('utf-8', { fatal: true }).decode(bytes) };
}

function ReferenceFrame({ html }: { html: string }) {
  const frame = useRef<HTMLIFrameElement>(null);
  useLayoutEffect(() => {
    const open = (event: MessageEvent) => {
      const target = frame.current?.contentWindow;
      if (
        !target ||
        event.source !== target ||
        event.origin !== 'null' ||
        event.data !== 'polaris.dispatch-reference.ready'
      )
        return;
      window.removeEventListener('message', open);
      // A sandboxed frame has an opaque origin and requires "*" for this one message.
      target.postMessage({ type: 'polaris.dispatch-reference.open', html }, '*');
    };
    window.addEventListener('message', open);
    return () => window.removeEventListener('message', open);
  }, [html]);
  return (
    <iframe
      ref={frame}
      title="调度总控原版交互预览"
      sandbox="allow-scripts"
      referrerPolicy="no-referrer"
      {...{ credentialless: '' }}
      src={`${referenceRoot}frame.html`}
      className="block min-h-[22rem] w-full flex-1 border-0 bg-[#050e15]"
    />
  );
}

export function DispatchReferencePreview() {
  const [file, setFile] = useState<File | null>(null);
  const [preview, setPreview] = useState<Preview>({ kind: 'loading' });
  useEffect(() => {
    const request = new AbortController();
    setPreview({ kind: 'loading' });
    void readReference(file, request.signal).then(
      (result) => {
        if (!request.signal.aborted) setPreview(result);
      },
      () => {
        const message = file
          ? '无法读取所选文件。请重新选择原版 preview.html。'
          : '无法读取内置预览。请选择本机的 preview.html。';
        if (!request.signal.aborted) setPreview({ kind: 'error', message });
      },
    );
    return () => request.abort();
  }, [file]);

  return (
    <section
      aria-label="原版交互预览"
      className="flex min-h-0 flex-1 flex-col overflow-auto bg-[var(--cx-paper)]"
    >
      <p className="flex shrink-0 flex-wrap items-baseline gap-x-3 gap-y-1 px-4 py-2 text-sm text-[var(--cx-ink-dim)]">
        <strong className="text-[var(--cx-ink)]">离线模拟</strong>
        预览中的任务、Agent 和运行状态均为演示数据。
      </p>
      {preview.kind === 'loading' && <p role="status">正在校验预览文件…</p>}
      {preview.kind === 'missing' && <p>当前未安装原版预览。请选择本机的 preview.html。</p>}
      {preview.kind === 'error' && (
        <p role="alert" className="text-[var(--cx-red)]">
          {preview.message}
        </p>
      )}
      {(preview.kind === 'missing' || preview.kind === 'error') && (
        <label className="inline-flex flex-wrap items-center gap-3 text-sm">
          选择原版 HTML
          <input
            type="file"
            accept=".html,.htm,text/html"
            onChange={(event) => {
              const selected = event.currentTarget.files?.[0];
              if (selected) setFile(selected);
              event.currentTarget.value = '';
            }}
          />
        </label>
      )}
      {preview.kind === 'ready' && <ReferenceFrame html={preview.html} />}
    </section>
  );
}
