import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { DispatchIdentity } from './dispatchGraph';

const referenceRoot = `${import.meta.env.BASE_URL}dispatch-reference/`;
const originalSize = 730189;
const originalSha256 = 'df381c1b23c0d2b4cab6c4f8481128949b3f3f2fdc2eaef10b2922720ff3b04b';
const mismatch = { kind: 'error', message: '预览文件与原版不匹配。请选择原版 preview.html。' } as const;
const roles = new Set<NonNullable<DispatchIdentity['role']>>(['pm', 'chief_engineer', 'director', 'qa']);
const bridge = `<script>
document.addEventListener('polaris:open-agent-workbench', function (event) {
  var detail = event && event.detail;
  if (!detail || !detail.instanceId || !detail.workspace || !detail.sessionId) return;
  event.preventDefault();
  parent.postMessage({
    type: 'polaris.dispatch-reference.open-agent',
    detail: {
      instanceId: String(detail.instanceId),
      workspace: String(detail.workspace),
      sessionId: String(detail.sessionId),
      role: typeof detail.role === 'string' ? detail.role : ''
    }
  }, '*');
});
</script>`;

type Preview =
  | { kind: 'loading' | 'missing' }
  | { kind: 'error'; message: string }
  | { kind: 'ready'; html: string };

export function hostPreviewDocument(html: string): string {
  const close = html.lastIndexOf('</body>');
  return close >= 0 ? `${html.slice(0, close)}${bridge}${html.slice(close)}` : `${html}${bridge}`;
}

export function workbenchIdentity(detail: unknown): DispatchIdentity | null {
  if (!detail || typeof detail !== 'object') return null;
  const value = detail as Record<string, unknown>;
  if (typeof value.instanceId !== 'string' || !value.instanceId) return null;
  if (typeof value.workspace !== 'string' || !value.workspace) return null;
  if (typeof value.sessionId !== 'string' || !value.sessionId) return null;
  const role = typeof value.role === 'string' && roles.has(value.role as NonNullable<DispatchIdentity['role']>)
    ? value.role as NonNullable<DispatchIdentity['role']>
    : undefined;
  return { instance: value.instanceId, workspace: value.workspace, runId: value.sessionId, role };
}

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
  return { kind: 'ready', html: hostPreviewDocument(new TextDecoder('utf-8', { fatal: true }).decode(bytes)) };
}

function ReferenceFrame({
  html,
  onOpenAgent,
}: {
  html: string;
  onOpenAgent?: (identity: DispatchIdentity) => void;
}) {
  const frame = useRef<HTMLIFrameElement>(null);
  useLayoutEffect(() => {
    let opened = false;
    const onMessage = (event: MessageEvent) => {
      const target = frame.current?.contentWindow;
      if (!target || event.source !== target) return;
      if (!opened && event.origin === 'null' && event.data === 'polaris.dispatch-reference.ready') {
        opened = true;
        // A sandboxed frame has an opaque origin and requires "*" for this one message.
        target.postMessage({ type: 'polaris.dispatch-reference.open', html }, '*');
        return;
      }
      if (event.origin !== window.location.origin || event.data?.type !== 'polaris.dispatch-reference.open-agent') return;
      const identity = workbenchIdentity(event.data.detail);
      if (identity) onOpenAgent?.(identity);
    };
    window.addEventListener('message', onMessage);
    return () => window.removeEventListener('message', onMessage);
  }, [html, onOpenAgent]);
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

export function DispatchReferencePreview({ onOpenAgent }: { onOpenAgent?: (identity: DispatchIdentity) => void }) {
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
      className="flex min-h-0 flex-1 flex-col overflow-hidden bg-[var(--cx-paper)]"
    >
      <p className="flex shrink-0 flex-wrap items-baseline gap-x-3 gap-y-1 px-4 py-2 text-sm text-[var(--cx-ink-dim)]">
        <strong className="text-[var(--cx-ink)]">三维总控</strong>
        原版关系图为离线样例。当前计划与名额在「工作区实况」。已绑定的 Agent 才会进入原工程工作台。
      </p>
      {preview.kind === 'loading' && <p role="status">正在校验预览文件…</p>}
      {preview.kind === 'missing' && <p>当前未安装原版预览。请选择本机的 preview.html。</p>}
      {preview.kind === 'error' && (
        <p role="alert" className="text-[var(--cx-red)]">
          {preview.message}
        </p>
      )}
      {(preview.kind === 'missing' || preview.kind === 'error') && (
        <label className="inline-flex flex-wrap items-center gap-3 px-4 pb-3 text-sm">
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
      {preview.kind === 'ready' && <ReferenceFrame html={preview.html} onOpenAgent={onOpenAgent} />}
    </section>
  );
}
