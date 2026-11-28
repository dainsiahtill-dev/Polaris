import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { DispatchBatch } from './DispatchBatch';
import { dispatchReadyWork } from '@/services/engineeringRunService';
vi.mock('@/services/engineeringRunService', () => ({ dispatchReadyWork: vi.fn() }));
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});
const version = 'a'.repeat(64);
describe('published-work dispatch', () => {
  it('pins one batch command to the selected workspace and plan', async () => {
    vi.mocked(dispatchReadyWork).mockResolvedValue({
      ok: true,
      data: {
        plan_sha256: version,
        request_key: 'plan',
        view: { workspace: '/bound' },
        results: [{ task_id: 'build', status: 'dispatched', agent_id: 'worker-A' }],
      },
    });
    render(<DispatchBatch workspace="/bound" version={version} requestKey="plan" />);
    fireEvent.click(screen.getByRole('button', { name: '派发就绪任务' }));
    expect(await screen.findByText(/worker-A/)).toBeVisible();
    expect(dispatchReadyWork).toHaveBeenCalledWith('/bound', version);
  });
  it('rejects an unrelated command receipt', async () => {
    vi.mocked(dispatchReadyWork).mockResolvedValue({
      ok: true,
      data: { plan_sha256: version, request_key: 'plan', view: { workspace: '/other' }, results: [] },
    });
    render(<DispatchBatch workspace="/bound" version={version} requestKey="plan" />);
    fireEvent.click(screen.getByRole('button', { name: '派发就绪任务' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('回执');
  });
});
