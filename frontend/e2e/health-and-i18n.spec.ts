import { expect, test } from '@playwright/test';
import { installMockApi } from './helpers/mock-api';
import {
  assertDirectionAndLang,
  assertNoHorizontalOverflow,
  assertNoRawI18nKeys,
  loginViaUi,
  switchLanguage,
} from './helpers/ui-helpers';

test.describe('Health monitor, multilingual RTL/LTR & overflow checks (AC-48, AC-52, AC-109..AC-112)', () => {
  test('displays outage banner when /api/health fails and auto-recovers on next poll', async ({
    page,
  }) => {
    await page.clock.install();
    const api = await installMockApi(page, { healthy: false });

    await page.goto('/login');
    await assertDirectionAndLang(page, 'he');

    const banner = page.locator('.ot-health-banner');
    await expect(banner).toBeVisible();
    await expect(banner.locator('.ot-health-banner__support')).toHaveAttribute(
      'href',
      'mailto:support@ontrack.test',
    );
    await assertNoRawI18nKeys(page);

    // Switch to English and verify translated banner text
    await switchLanguage(page, 'en');
    await expect(banner).toContainText(/Server is down/i);

    // Restore health and fast-forward the 60s health polling interval
    api.healthy = true;
    await page.clock.runFor(61_000);
    await expect(banner).toHaveCount(0);
  });

  test('runtime language toggle performs zero page reload and preserves unsaved input state', async ({
    page,
  }) => {
    await installMockApi(page);
    await page.goto('/login');
    await assertDirectionAndLang(page, 'he');

    await page.evaluate(() => {
      (window as unknown as Record<string, unknown>)['__otNoReloadSentinel'] = 'alive';
    });
    await page.getByTestId('login-username').fill('unsaved_rider_name');

    await switchLanguage(page, 'en');
    const sentinelEn = await page.evaluate(
      () => (window as unknown as Record<string, unknown>)['__otNoReloadSentinel'],
    );
    expect(sentinelEn).toBe('alive');
    await expect(page.getByTestId('login-username')).toHaveValue('unsaved_rider_name');

    await switchLanguage(page, 'he');
    const sentinelHe = await page.evaluate(
      () => (window as unknown as Record<string, unknown>)['__otNoReloadSentinel'],
    );
    expect(sentinelHe).toBe('alive');
    await expect(page.getByTestId('login-username')).toHaveValue('unsaved_rider_name');
  });

  test('persists guest language in localStorage and syncs authenticated preference via PATCH /api/me/preferences', async ({
    page,
  }) => {
    const api = await installMockApi(page);
    await page.goto('/login');
    await assertDirectionAndLang(page, 'he');

    // Guest selects English -> persists across reload in localStorage
    await switchLanguage(page, 'en');
    const storedGuest = await page.evaluate(() => localStorage.getItem('ontrack.preferred_language'));
    expect(storedGuest).toBe('en');

    await page.reload();
    await assertDirectionAndLang(page, 'en');

    // Login as riderregular whose account preference is 'he' -> applies account language
    await loginViaUi(page, 'riderregular');
    await assertDirectionAndLang(page, 'he');

    // Switch to English while authenticated -> triggers PATCH /api/me/preferences
    await switchLanguage(page, 'en');
    await expect
      .poll(() => api.getRequestsFor('/api/me/preferences', 'PATCH').length)
      .toBeGreaterThanOrEqual(1);
    const patchReq = api.getRequestsFor('/api/me/preferences', 'PATCH').at(-1);
    expect(patchReq?.body).toEqual({ preferred_language: 'en' });

    // Reloading authenticated session keeps 'en'
    await page.reload();
    await assertDirectionAndLang(page, 'en');
  });

  test('renders key authenticated & admin routes without horizontal overflow or raw i18n keys in both RTL and LTR', async ({
    page,
  }) => {
    await installMockApi(page, { initialUser: 'adminsys' });

    const routes = [
      '/track-map',
      '/my-tracks',
      '/admin/config',
      '/admin/map',
      '/admin/users',
      '/admin/imports',
      '/admin/playground',
    ];

    for (const targetRoute of routes) {
      await page.goto(targetRoute);
      await switchLanguage(page, 'he');
      await assertNoRawI18nKeys(page);
      await assertNoHorizontalOverflow(page);

      await switchLanguage(page, 'en');
      await assertNoRawI18nKeys(page);
      await assertNoHorizontalOverflow(page);
    }
  });
});
