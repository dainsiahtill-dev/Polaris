import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { authorWorkPlan } from '@/services/engineeringRunService';
import { DispatchGoalForm } from './DispatchGoalForm';

vi.mock('@/services/engineeringRunService', () => ({ authorWorkPlan: vi.fn() }));
it('publishes only from the normal goal endpoint, reusing the request identity after an uncertain failure', async () => {
  const published = vi.fn(),
    digest = 'c'.repeat(64);
  vi.mocked(authorWorkPlan)
    .mockResolvedValueOnce({ ok: false, error: '执行结果未知' })
    .mockImplementationOnce(async (input) => ({
      ok: true,
      data: {
        view: {
          published: true,
          workspace: input.workspace,
          request_key: input.request_key,
          plan_sha256: digest,
        },
      },
    }));
  render(<DispatchGoalForm workspace="/work" onPublished={published} />);
  fireEvent.click(screen.getByText('从目标发布计划'));
  fireEvent.change(screen.getByLabelText('项目标识'), { target: { value: 'release' } });
  fireEvent.change(screen.getByLabelText('客户目标'), { target: { value: '保存后重新打开相同作品' } });
  fireEvent.click(screen.getByRole('button', { name: '由 PM / CE 规划并发布' }));
  expect(await screen.findByText('执行结果未知')).toBeInTheDocument();
  expect(published).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: '由 PM / CE 规划并发布' }));
  await waitFor(() => expect(published).toHaveBeenCalledOnce());
  const [first, second] = vi.mocked(authorWorkPlan).mock.calls.map((c) => c[0]);
  expect(second).toEqual(first);
  expect(Object.keys(first).sort()).toEqual(
    ['workspace', 'request_key', 'project', 'goal', 'materials'].sort(),
  );
  expect(published).toHaveBeenCalledWith(first.request_key);
});
