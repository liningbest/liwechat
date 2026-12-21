import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { expect, test, type Page } from '@playwright/test';

interface Fixtures {
  token: string;
  single_parent: string;
  single_backup: string;
  multi_parent: string;
  multi_first: string;
  multi_second: string;
  broken_backup: string;
}

// Written by tests/e2e/fixture_server.py before it starts serving.
const fx: Fixtures = JSON.parse(readFileSync(fileURLToPath(new URL('./.fixtures.json', import.meta.url)), 'utf-8'));

async function openBackups(page: Page) {
  await page.goto(`/#token=${fx.token}`);
  await page.getByRole('button', { name: '备份', exact: true }).click();
  const input = page.getByPlaceholder(/iPhone 备份文件夹/);
  await expect(input).toBeVisible();
  return input;
}

const importButton = (page: Page) => page.getByRole('button', { name: '导入 iPhone 备份', exact: true });

test.describe('iPhone 备份路径诊断', () => {
  test('选了上层文件夹：自动改用里面的备份，并显示备份信息与抽样说明', async ({ page }) => {
    const input = await openBackups(page);
    await input.fill(fx.single_parent);

    await expect(input).toHaveValue(fx.single_backup);
    await expect(page.getByText('已自动定位到里面唯一的一份备份')).toBeVisible();
    await expect(page.getByText(/Test iPhone（iOS 19\.2）/)).toBeVisible();
    await expect(page.getByText('还没导入过这个微信账号')).toBeVisible();
    await expect(page.getByTestId('ios-integrity')).toContainText('抽样检查');
    await expect(page.getByTestId('ios-integrity')).toContainText('不是逐个全量校验');
    await expect(importButton(page)).toBeEnabled();
    // The real vault location is shown, not a hard-coded ~/.liwechat/vault.
    await expect(page.getByTestId('vault-dir')).toContainText('liwechat-e2e-');
  });

  test('切换到别的页面再回来：直接显示上次结果，不再转圈重新检查', async ({ page }) => {
    const input = await openBackups(page);
    await input.fill(fx.single_backup);
    await expect(page.getByText(/Test iPhone（iOS 19\.2）/)).toBeVisible();

    await page.getByRole('button', { name: '聊天', exact: true }).click();
    await page.getByRole('button', { name: '备份', exact: true }).click();
    // Shown straight from the cache: the card is there and no spinner appears.
    await expect(page.getByText(/Test iPhone（iOS 19\.2）/)).toBeVisible({ timeout: 1_000 });
    await expect(page.getByText('正在检查这份备份')).toHaveCount(0);
  });

  test('直接选了 Manifest.db：自动改用整个备份文件夹', async ({ page }) => {
    const input = await openBackups(page);
    await input.fill(`${fx.single_backup}/Manifest.db`);
    await expect(input).toHaveValue(fx.single_backup);
    await expect(importButton(page)).toBeEnabled();
  });

  test('文件夹里有多份备份：列出来让用户选，选中后才能导入', async ({ page }) => {
    const input = await openBackups(page);
    await input.fill(fx.multi_parent);

    await expect(page.getByText('这个文件夹里有 2 份 iPhone 备份')).toBeVisible();
    await expect(importButton(page)).toBeDisabled();

    const suffix = fx.multi_second.slice(-6);
    await page.getByRole('button', { name: new RegExp(suffix) }).click();
    await expect(input).toHaveValue(fx.multi_second);
    await expect(page.getByText(/Test iPhone（iOS 19\.2）/)).toBeVisible();
    await expect(importButton(page)).toBeEnabled();
  });

  test('移动硬盘没插：说明原因并禁用导入', async ({ page }) => {
    const input = await openBackups(page);
    await input.fill('/Volumes/LiWeChatE2EMissingDrive/iPhone/00008150-ABC');

    await expect(page.getByText('移动硬盘「LiWeChatE2EMissingDrive」没有连接')).toBeVisible();
    await expect(importButton(page)).toBeDisabled();
    await expect(importButton(page)).toHaveAttribute('title', /没有连接/);
  });
});

test.describe('后台任务', () => {
  test('导入失败时显示能看懂的失败提示', async ({ page }) => {
    const input = await openBackups(page);
    await input.fill(fx.broken_backup);
    await expect(page.getByText(/Test iPhone（iOS 19\.2）/)).toBeVisible();

    await importButton(page).click();
    const banner = page.getByText(/^导入 iPhone 微信备份：/);
    await expect(banner).toBeVisible({ timeout: 30_000 });
    await expect(banner).toContainText('数据库文件已损坏或不完整');
    await expect(banner).toContainText('重新备份');
  });

  test('清理无引用媒体：取消确认不删除，确认后清理并自动刷新', async ({ page }) => {
    await openBackups(page);
    await page.getByRole('button', { name: '扫描', exact: true }).click();
    const pending = page.getByText(/^可清理 \d+ 个/);
    await expect(pending).toBeVisible();
    const before = await pending.textContent();

    // 1) Dismiss the confirmation: nothing may be deleted.
    let confirmText = '';
    page.once('dialog', (d) => {
      confirmText = d.message();
      void d.dismiss();
    });
    await page.getByRole('button', { name: '清理', exact: true }).click();
    await expect.poll(() => confirmText).toContain('删除后无法恢复');
    await page.getByRole('button', { name: '重新扫描', exact: true }).click();
    await expect(pending).toHaveText(before ?? '');

    // 2) Accept: the cleanup job runs and the card refreshes by itself.
    page.once('dialog', (d) => void d.accept());
    await page.getByRole('button', { name: '清理', exact: true }).click();
    await expect(page.getByText(/^清理无引用媒体：已删除无引用媒体/)).toBeVisible({ timeout: 30_000 });
    await expect(page.getByText('没有需要清理的文件')).toBeVisible({ timeout: 30_000 });
  });
});

test.describe('Windows 界面', () => {
  test.use({
    userAgent:
      'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36',
  });

  test('标题、指引和清理说明按 Windows 显示，不提访达和 APFS', async ({ page }) => {
    const errors: string[] = [];
    page.on('pageerror', (e) => errors.push(e.message));
    const input = await openBackups(page);

    await expect(page.getByText('iPhone 本地备份导入（iTunes / Apple 设备，免密钥）')).toBeVisible();
    await expect(input).toHaveAttribute('placeholder', /MobileSync\\Backup\\<设备ID>/);
    await page.getByRole('button', { name: '怎么做备份？' }).click();
    await expect(page.getByText('在 Windows 电脑上做一份 iPhone 备份')).toBeVisible();
    await expect(page.getByText(/Microsoft Store 安装「Apple 设备」App/)).toBeVisible();

    await expect(page.getByText(/Windows 上导入时媒体是完整复制到聊天库的/)).toBeVisible();
    const section = page.locator('main');
    await expect(section).not.toContainText('APFS');
    await expect(section).not.toContainText('访达');
    await expect(page.getByRole('button', { name: '打开系统设置' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: '启动提取向导' })).toHaveCount(0);
    expect(errors).toEqual([]);
  });
});
