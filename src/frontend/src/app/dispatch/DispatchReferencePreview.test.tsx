import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { DispatchReferencePreview, hostPreviewDocument } from './DispatchReferencePreview';

const fingerprint = 'df381c1b23c0d2b4cab6c4f8481128949b3f3f2fdc2eaef10b2922720ff3b04b';
const fixture = new TextEncoder().encode('<html lang="zh"></html>'.padEnd(730189));

function approveFixture() {
  const digest = vi
    .fn()
    .mockResolvedValue(Uint8Array.from(fingerprint.match(/../g)!, (hex) => parseInt(hex, 16)).buffer);
  vi.stubGlobal('crypto', { subtle: { digest } });
  return digest;
}

function serve(body: BodyInit | null, status = 200, type = 'text/plain') {
  const fetchPreview = vi
    .fn()
    .mockResolvedValue(new Response(body, { status, headers: { 'Content-Type': type } }));
  vi.stubGlobal('fetch', fetchPreview);
  return fetchPreview;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('original dispatch preview', () => {
  it('ships the approved offline console and its third-party notices in a clean checkout', () => {
    const directory = resolve(dirname(fileURLToPath(import.meta.url)), '../../../public/dispatch-reference');
    const original = readFileSync(resolve(directory, 'preview.html.txt'));
    expect(createHash('sha256').update(original).digest('hex')).toBe(fingerprint);
    expect(readFileSync(resolve(directory, 'THIRD-PARTY-LICENSES.txt'), 'utf8')).toContain(
      'three.js authors',
    );
  });
  it('ships a static host that can execute inline interactions with no external resources', () => {
    const filename = resolve(
      dirname(fileURLToPath(import.meta.url)),
      '../../../public/dispatch-reference/frame.html',
    );
    const html = new DOMParser().parseFromString(readFileSync(filename, 'utf8'), 'text/html');
    const policy = html.querySelector('meta[http-equiv="Content-Security-Policy"]')!.getAttribute('content')!;
    const rules = Object.fromEntries(policy.split(';').map((rule) => rule.trim().split(/\s+/, 2)));
    expect(rules).toMatchObject({
      'default-src': "'none'",
      'script-src': "'unsafe-inline'",
      'style-src': "'unsafe-inline'",
      'connect-src': "'none'",
      'frame-src': "'none'",
      'form-action': "'none'",
      'base-uri': "'none'",
    });
    expect(policy).not.toMatch(/https?:|'self'|unsafe-eval|\*/);
    expect(html.querySelector('script[src], iframe[src], link[href]')).toBeNull();
    const contentFrame = html.querySelector('iframe[title="原版预览内容"]');
    expect(contentFrame?.getAttribute('sandbox')).toBe('allow-scripts');
    expect(contentFrame?.getAttribute('referrerpolicy')).toBe('no-referrer');
  });

  it('loads local bytes on mount and sends only the verified HTML to its own opaque frame once', async () => {
    const digest = approveFixture();
    const fetchPreview = serve(fixture.buffer);
    render(<DispatchReferencePreview />);
    const frame = await screen.findByTitle<HTMLIFrameElement>('调度总控原版交互预览');
    expect(screen.getByText('三维总控')).toBeInTheDocument();
    expect(fetchPreview).toHaveBeenCalledWith(
      '/dispatch-reference/preview.html.txt',
      expect.objectContaining({
        credentials: 'omit',
        referrerPolicy: 'no-referrer',
        redirect: 'error',
      }),
    );
    expect(digest).toHaveBeenCalledWith('SHA-256', expect.anything());
    expect(frame.getAttribute('sandbox')).toBe('allow-scripts');
    expect(frame.getAttribute('referrerpolicy')).toBe('no-referrer');
    expect(frame.hasAttribute('credentialless')).toBe(true);
    expect(frame.getAttribute('src')).toBe('/dispatch-reference/frame.html');
    expect(frame.hasAttribute('srcdoc')).toBe(false);
    const post = vi.spyOn(frame.contentWindow!, 'postMessage').mockImplementation(() => {});
    const ready = (source: Window, origin = 'null') =>
      window.dispatchEvent(
        new MessageEvent('message', {
          source,
          origin,
          data: 'polaris.dispatch-reference.ready',
        }),
      );
    ready(window);
    ready(frame.contentWindow!, window.location.origin);
    expect(post).not.toHaveBeenCalled();
    ready(frame.contentWindow!);
    ready(frame.contentWindow!);
    expect(post).toHaveBeenCalledTimes(1);
    expect(post).toHaveBeenCalledWith(
      {
        type: 'polaris.dispatch-reference.open',
        html: hostPreviewDocument(new TextDecoder('utf-8').decode(fixture)),
      },
      '*',
    );
  });

  it('opens only a fully bound engineering run from the preview frame', async () => {
    approveFixture();
    serve(fixture.buffer);
    const open = vi.fn();
    render(<DispatchReferencePreview onOpenAgent={open} />);
    const frame = await screen.findByTitle<HTMLIFrameElement>('调度总控原版交互预览');
    const send = (detail: Record<string, string>, origin = window.location.origin, source: Window | null = frame.contentWindow) =>
      window.dispatchEvent(new MessageEvent('message', {
        source,
        origin,
        data: { type: 'polaris.dispatch-reference.open-agent', detail },
      }));
    send({ instanceId: 'inst-1', workspace: '/ws', sessionId: 'run-1', role: 'director' });
    send({ instanceId: 'inst-1', workspace: '/ws', sessionId: 'run-2', role: 'Director' });
    send({ instanceId: 'inst-1', workspace: '/ws', sessionId: 'run-3' }, 'null');
    send({ instanceId: '', workspace: '/ws', sessionId: 'run-4' });
    send({ instanceId: 'other', workspace: '/other', sessionId: 'run-5' }, window.location.origin, window);
    expect(open).toHaveBeenNthCalledWith(1, { instance: 'inst-1', workspace: '/ws', runId: 'run-1', role: 'director' });
    expect(open).toHaveBeenNthCalledWith(2, { instance: 'inst-1', workspace: '/ws', runId: 'run-2' });
    expect(open).toHaveBeenCalledTimes(2);
  });

  it.each([
    [404, 'text/plain'],
    [200, 'text/html'],
  ] as const)('offers local import for an unconfigured site (%s, %s)', async (status, mime) => {
    const fetchPreview = serve(null, status, mime);
    const digest = approveFixture();
    render(<DispatchReferencePreview />);
    const input = await screen.findByLabelText('选择原版 HTML');
    expect(screen.getByText(/当前未安装原版预览/)).toBeInTheDocument();
    const file = new File([fixture.buffer], 'preview.html', { type: 'text/html' });
    Object.defineProperty(file, 'arrayBuffer', { value: async () => fixture.buffer });
    fireEvent.change(input, { target: { files: [file] } });
    await screen.findByTitle('调度总控原版交互预览');
    expect(digest).toHaveBeenCalledTimes(1);
    expect(fetchPreview).toHaveBeenCalledTimes(1);
  });

  it('rejects altered bytes before creating a frame and keeps the picker available', async () => {
    const badDigest = vi.fn().mockResolvedValue(new Uint8Array(32).buffer);
    vi.stubGlobal('crypto', { subtle: { digest: badDigest } });
    serve(fixture.buffer);
    render(<DispatchReferencePreview />);
    expect(await screen.findByRole('alert')).toHaveTextContent(/与原版不匹配/);
    expect(screen.queryByTitle('调度总控原版交互预览')).toBeNull();
    const input = screen.getByLabelText('选择原版 HTML');
    const file = new File(['unexpected'], 'preview.html');
    fireEvent.change(input, { target: { files: [file] } });
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(/与原版不匹配/));
    expect(badDigest).toHaveBeenCalledTimes(1);
  });

  it('shows an asset-serving error and aborts pending reads when the view is closed', async () => {
    const failed = serve(null, 503);
    const first = render(<DispatchReferencePreview />);
    expect(await screen.findByRole('alert')).toHaveTextContent('503');
    expect(screen.getByLabelText('选择原版 HTML')).toBeInTheDocument();
    first.unmount();
    expect(failed.mock.calls[0][1].signal.aborted).toBe(true);
    const pending = vi.fn().mockReturnValue(new Promise(() => {}));
    vi.stubGlobal('fetch', pending);
    const second = render(<DispatchReferencePreview />);
    expect(screen.getByRole('status')).toBeInTheDocument();
    second.unmount();
    expect(pending.mock.calls[0][1].signal.aborted).toBe(true);
  });

  it('lets users recover from a network read error using their local original', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')));
    render(<DispatchReferencePreview />);
    expect(await screen.findByRole('alert')).toHaveTextContent('无法读取内置预览');
    expect(screen.getByLabelText('选择原版 HTML')).toBeInTheDocument();
  });

  it('explains the secure-context requirement if cryptographic verification is unavailable', async () => {
    vi.stubGlobal('crypto', {});
    serve(fixture.buffer);
    render(<DispatchReferencePreview />);
    expect(await screen.findByRole('alert')).toHaveTextContent(/HTTPS 或 localhost/);
    expect(screen.queryByTitle('调度总控原版交互预览')).toBeNull();
  });
});
