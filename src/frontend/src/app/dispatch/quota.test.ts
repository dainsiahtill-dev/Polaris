import { describe, expect, it } from 'vitest';
import { concealDispatchable, externalHoldLine, poolLines, subjectLines } from './quota';
import { parseCapacity } from './workPlan';

describe('pool remainder sources', () => {
  it('keeps a confirmed remainder on the account reading instead of the host allocation', () => {
    const capacity = parseCapacity({
      scope: 'host_shared_pool',
      unknown: [],
      pools: [
        {
          pool_id: 'shared',
          limit: 6,
          occupied: 1,
          local_upper_bound: 5,
          dispatchable: 3,
          dispatchable_source: 'host:subscription-reading',
          subscription_limit: 8,
          source: 'host:lab',
        },
      ],
      dispatchable: 3,
    });
    const line = poolLines(capacity).find((item) => item.label === 'shared')?.text ?? '';
    expect(line).toContain('闲置可派 3');
    expect(line).toContain('账户上限 8');
    expect(line).toContain('host:subscription-reading');
    expect(line).toContain('分配来源 host:lab');
    expect(line).not.toContain('来源：host:lab');
  });

  it('does not borrow the host allocation when a confirmed remainder has no reading source', () => {
    const capacity = parseCapacity({
      scope: 'host_shared_pool',
      unknown: [],
      pools: [
        {
          pool_id: 'shared',
          limit: 6,
          dispatchable: 3,
          source: 'host:lab',
        },
      ],
      dispatchable: 3,
    });
    const line = poolLines(capacity).find((item) => item.label === 'shared')?.text ?? '';
    expect(line).toContain('闲置可派 3');
    expect(line).toContain('账户读数来源缺失');
    expect(line).not.toContain('来源：host:lab');
  });

  it('shows each pool remainder source when the total dispatchable count is still unknown', () => {
    const capacity = parseCapacity({
      scope: 'host_shared_pool',
      unknown: [{ field: 'dispatchable', source: '账户余量未覆盖全部资源池，不能确认可派数' }],
      pools: [
        {
          pool_id: 'alpha',
          limit: 2,
          occupied: 0,
          local_upper_bound: 2,
          dispatchable: 1,
          source: 'host:alpha',
        },
        {
          pool_id: 'beta',
          limit: 3,
          occupied: 0,
          local_upper_bound: 3,
          dispatchable: null,
          dispatchable_source: '账户余量未覆盖该资源池，不能确认该池可派数',
          source: 'host:beta',
        },
      ],
      subscription_limit: null,
      platform_limit: 5,
      reserved: 0,
      occupied: 0,
      local_upper_bound: 5,
      dispatchable: null,
    });
    const lines = poolLines(capacity);
    expect(lines.find((line) => line.label === 'alpha')?.text).toContain('可派 1');
    expect(lines.find((line) => line.label === 'beta')?.text).toContain('账户余量未覆盖该资源池，不能确认该池可派数');
    expect(lines.find((line) => line.label === 'beta')?.text).not.toContain('未覆盖全部资源池');
  });

  it('replaces a pool remainder source when the reading can no longer be confirmed', () => {
    const capacity = parseCapacity({
      scope: 'host_shared_pool',
      unknown: [{ field: 'dispatchable', source: '账户余量未覆盖全部资源池，不能确认可派数' }],
      pools: [
        {
          pool_id: 'beta',
          limit: 3,
          dispatchable: null,
          dispatchable_source: '账户余量未覆盖该资源池，不能确认该池可派数',
        },
      ],
      dispatchable: null,
    });
    const concealed = concealDispatchable(capacity!, '连接中断，不能确认可派数');
    expect(poolLines(concealed).find((line) => line.label === 'beta')?.text).toContain('连接中断，不能确认可派数');
    expect(poolLines(concealed).find((line) => line.label === 'beta')?.text).not.toContain('未覆盖该资源池');
  });

  it('shows a disabled pool as zero new slots without inventing a release time', () => {
    const capacity = parseCapacity({
      scope: 'host_shared_pool',
      unknown: [],
      pools: [
        {
          pool_id: 'retired',
          limit: 2,
          occupied: 1,
          local_upper_bound: 1,
          dispatchable: 0,
          dispatchable_source: '该资源池已停用，新增可派数为 0',
          disabled: true,
          source: 'host:retired',
        },
      ],
      dispatchable: 0,
    });
    const line = poolLines(capacity).find((item) => item.label === 'retired')?.text ?? '';
    expect(line).toContain('可派 0');
    expect(line).toContain('停用');
    expect(line).toContain('已占用 1');
    expect(line).not.toContain('解除');
  });

  it('shows a throttled pool as zero new slots and withdraws that number when the reading stops', () => {
    const capacity = parseCapacity({
      scope: 'host_shared_pool',
      unknown: [],
      pools: [
        {
          pool_id: 'throttled',
          limit: 2,
          occupied: 1,
          local_upper_bound: 1,
          dispatchable: 0,
          dispatchable_source: '该资源池限流，新增可派数为 0',
          rate_limited: true,
          source: 'host:throttled',
        },
      ],
      dispatchable: 0,
    });
    const line = poolLines(capacity).find((item) => item.label === 'throttled')?.text ?? '';
    expect(line).toContain('可派 0');
    expect(line).toContain('限流');
    expect(line).toContain('已占用 1');
    expect(line).not.toContain('可派 未知');
    const concealed = concealDispatchable(capacity!, '连接中断，不能确认可派数');
    expect(poolLines(concealed).find((item) => item.label === 'throttled')?.text).toContain('可派 未知');
    expect(poolLines(concealed).find((item) => item.label === 'throttled')?.text).toContain('连接中断，不能确认可派数');
  });

  it('shows a disabled model as zero new slots and withdraws that number when the reading stops', () => {
    const capacity = parseCapacity({
      scope: 'host_shared_pool',
      unknown: [],
      pools: [],
      subjects: [
        {
          kind: 'model',
          id: 'acme/slow',
          dispatchable: 0,
          dispatchable_source: '该模型已停用，新增可派数为 0',
          disabled: true,
          source: 'host:model',
        },
      ],
      dispatchable: null,
    });
    const line = subjectLines(capacity).find((item) => item.label === 'acme/slow')?.text ?? '';
    expect(line).toContain('可派 0');
    expect(line).toContain('停用');
    expect(line).toContain('模型');
    expect(line).not.toContain('解除');
    const concealed = concealDispatchable(capacity!, '连接中断，不能确认可派数');
    const hidden = subjectLines(concealed).find((item) => item.label === 'acme/slow')?.text ?? '';
    expect(hidden).toContain('可派 未知');
    expect(hidden).toContain('连接中断，不能确认可派数');
    expect(hidden).not.toContain('解除');
  });

  it('shows holds from other instances and does not invent zero when the reading is absent', () => {
    const capacity = parseCapacity({
      scope: 'host_shared_pool',
      unknown: [],
      external_holds: 1,
      pools: [{ pool_id: 'physical', occupied: 1, limit: 2, external_holds: 1 }],
      dispatchable: null,
    });
    expect(externalHoldLine(capacity).text).toBe('1');
    expect(poolLines(capacity).find((line) => line.label === 'physical')?.text).toContain('其他实例占用 1');
    const missing = parseCapacity({ scope: 'host_shared_pool', unknown: [], pools: [], dispatchable: null });
    expect(externalHoldLine(missing).text).toContain('未知');
    expect(externalHoldLine(missing).text).not.toContain('0');
  });
});
