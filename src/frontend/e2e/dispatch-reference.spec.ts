import { expect, test } from '@playwright/test';

test.use({ reducedMotion: 'reduce', launchOptions: { args: ['--use-angle=swiftshader', '--enable-unsafe-swiftshader'] } });

for (const width of [390, 1440]) {
  test(`open the packaged dispatch graph at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.goto('/');
    if (width < 768) await page.getByLabel('切换工作区页面').selectOption('dispatch');
    else await page.getByRole('button', { name: '调度总控', exact: true }).click();
    await page.getByRole('button', { name: '原版交互预览' }).click();
    const host = page.locator('iframe[title="调度总控原版交互预览"]');
    const preview = host.contentFrame().frameLocator('iframe[title="原版预览内容"]');
    const canvas = preview.locator('#orb-canvas');
    await expect(canvas).toHaveAttribute('data-nodes', '29');
    await preview.locator('button[data-view="plan"]').click();
    await expect(canvas).toHaveAttribute('data-view', 'plan');
    await expect(canvas).toHaveAttribute('data-edges', '144');
    expect((await host.boundingBox())!.width).toBeLessThanOrEqual(width);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });
}
