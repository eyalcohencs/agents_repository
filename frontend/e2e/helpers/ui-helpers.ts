import { expect, type Page } from '@playwright/test';

const RAW_I18N_KEY_PATTERN = /\b(?:shared|auth|map|upload|admin)\.[a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)+\b/;

export async function assertDirectionAndLang(page: Page, lang: 'he' | 'en'): Promise<void> {
  const expectedDir = lang === 'he' ? 'rtl' : 'ltr';
  await expect(page.locator('html')).toHaveAttribute('lang', lang);
  await expect(page.locator('html')).toHaveAttribute('dir', expectedDir);
}

export async function switchLanguage(page: Page, target: 'he' | 'en'): Promise<void> {
  const label = target === 'he' ? 'עברית' : 'EN';
  const selectorBtn = page
    .locator('ot-navbar ot-language-selector button, ot-language-selector button')
    .filter({ hasText: label })
    .first();
  await expect(selectorBtn).toBeVisible();
  await selectorBtn.click();
  await assertDirectionAndLang(page, target);
}

export async function assertNoHorizontalOverflow(page: Page): Promise<void> {
  const metrics = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }));
  expect(
    metrics.scrollWidth,
    `Expected no horizontal overflow (scrollWidth=${metrics.scrollWidth}, innerWidth=${metrics.innerWidth})`,
  ).toBeLessThanOrEqual(metrics.innerWidth);
}

export async function assertNoRawI18nKeys(page: Page): Promise<void> {
  const text = await page.evaluate(() => document.body.innerText ?? '');
  const match = RAW_I18N_KEY_PATTERN.exec(text);
  expect(match, `Unexpected raw i18n key rendered in UI: ${match?.[0] ?? ''}`).toBeNull();
}

export async function loginViaUi(
  page: Page,
  username: string,
  password = 'Password123!',
): Promise<void> {
  await page.goto('/login');
  await page.getByTestId('login-username').fill(username);
  await page.getByTestId('login-password').fill(password);
  await page.getByTestId('login-submit-btn').click();
  await expect(page).toHaveURL(/\/track-map$/);
}

/**
 * Clicks/taps the Leaflet map canvas at an offset relative to its center.
 * Uses Playwright's `.click({ position })` so it works identically on desktop mouse and mobile viewports.
 */
export async function clickMapAtOffset(
  page: Page,
  dx = 0,
  dy = 0,
  mapSelector = '.ot-map-canvas',
): Promise<void> {
  const canvas = page.locator(mapSelector).first();
  await expect(canvas).toBeVisible();
  await canvas.scrollIntoViewIfNeeded();
  const box = await canvas.boundingBox();
  expect(box, `Expected bounding box for ${mapSelector}`).not.toBeNull();
  const x = Math.max(8, Math.min((box?.width ?? 200) - 8, (box?.width ?? 200) / 2 + dx));
  const y = Math.max(8, Math.min((box?.height ?? 200) - 8, (box?.height ?? 200) / 2 + dy));
  await canvas.click({ position: { x, y } });
}

export function globalLoadingOverlay(page: Page) {
  return page.locator('.ot-loading-overlay');
}
