import { lazy, Suspense, useEffect, useState, type ComponentProps } from 'react';
import { DispatchConsole } from './DispatchConsole';

const ReferencePreview = lazy(() =>
  import('./DispatchReferencePreview').then((m) => ({ default: m.DispatchReferencePreview })),
);
type Source = 'live' | 'preview';
function selectedSource(): Source | null {
  const choice = new URLSearchParams(window.location.search).get('dispatch_source');
  return choice === 'live' || choice === 'preview' ? choice : null;
}

export default function DispatchPage(props: ComponentProps<typeof DispatchConsole>) {
  const [choice, setSource] = useState(selectedSource);
  const source = choice ?? (props.workspace ? 'live' : 'preview');
  useEffect(() => {
    const restore = () => setSource(selectedSource());
    window.addEventListener('popstate', restore);
    return () => window.removeEventListener('popstate', restore);
  }, []);
  function navigate(next: 'live' | 'preview') {
    if (source === next) return;
    const url = new URL(window.location.href);
    url.searchParams.set('dispatch_source', next);
    window.history.pushState(window.history.state, '', url);
    setSource(next);
  }
  return (
    <div data-dispatch-page className="flex min-h-0 min-w-0 flex-1 flex-col">
      <nav
        aria-label="调度总控数据来源"
        className="flex shrink-0 items-center gap-1 border-b border-[var(--cx-line)] bg-[var(--cx-paper)] px-4 py-2"
      >
        {(
          [
            ['live', '工作区实况'],
            ['preview', '原版交互预览'],
          ] as const
        ).map(([key, label]) => (
          <button
            key={key}
            type="button"
            aria-pressed={source === key}
            onClick={() => navigate(key)}
            className={
              source === key
                ? 'rounded-md bg-[var(--cx-teal)] px-3 py-1.5 text-sm font-semibold text-white'
                : 'rounded-md px-3 py-1.5 text-sm text-[var(--cx-ink-dim)] hover:bg-[var(--cx-line)]'
            }
          >
            {label}
          </button>
        ))}
      </nav>
      {source === 'preview' ? (
        <Suspense
          fallback={
            <p role="status" className="p-4">
              载入交互预览…
            </p>
          }
        >
          <ReferencePreview onOpenAgent={props.onOpenAgent} />
        </Suspense>
      ) : (
        <DispatchConsole key={props.workspace} {...props} />
      )}
    </div>
  );
}
