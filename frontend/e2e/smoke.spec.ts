import { expect, test } from '@playwright/test';
import { installMockApi } from './helpers/mock-api';
import {
  assertDirectionAndLang,
  assertNoHorizontalOverflow,
  assertNoRawI18nKeys,
  switchLanguage,
} from './helpers/ui-helpers';

test.describe('OnTrack SPA bootstrap smoke (AC-50, AC-51, AC-52, AC-109)', () => {
  test('redirects root to /login in Hebrew RTL default and toggles to English LTR without overflow', async ({
    page,
  }) => {
    await installMockApi(page);

    await page.goto('/');
    await expect(page).toHaveURL(/\/login$/);
    await assertDirectionAndLang(page, 'he');
    await expect(page.getByRole('link', { name: 'OnTrack' })).toBeVisible();
    await expect(page.getByTestId('login-form')).toBeVisible();
    await assertNoRawI18nKeys(page);
    await assertNoHorizontalOverflow(page);

    await switchLanguage(page, 'en');
    await expect(page.getByRole('heading', { level: 1 })).toContainText(/sign in|login|welcome/i);
    await assertNoRawI18nKeys(page);
    await assertNoHorizontalOverflow(page);
  });

  test('supports direct navigation, hard reload, 9 sections, and back to login on /privacy-and-terms-of-use', async ({
    page,
  }) => {
    await installMockApi(page);

    const response = await page.goto('/privacy-and-terms-of-use');
    expect(response?.status()).toBe(200);
    await assertDirectionAndLang(page, 'he');
    await expect(page.getByTestId('legal-page')).toBeVisible();
    await expect(page.getByTestId('legal-section-item')).toHaveCount(9);
    await assertNoRawI18nKeys(page);
    await assertNoHorizontalOverflow(page);

    await switchLanguage(page, 'en');
    await expect(page.getByTestId('legal-title')).toContainText(/Privacy Policy & Terms of Use/i);
    await expect(page.getByTestId('legal-section-item')).toHaveCount(9);
    await assertNoHorizontalOverflow(page);

    const reloadResponse = await page.reload();
    expect(reloadResponse?.status()).toBe(200);
    await assertDirectionAndLang(page, 'en');
    await expect(page.getByTestId('legal-title')).toContainText(/Privacy Policy & Terms of Use/i);
    await expect(page.getByTestId('legal-section-item')).toHaveCount(9);

    await page.getByTestId('legal-back-to-login').click();
    await expect(page).toHaveURL(/\/login$/);
  });

  test('renders 404 page in Hebrew RTL and English LTR and returns home to /login', async ({
    page,
  }) => {
    await installMockApi(page);

    await page.goto('/non-existent-route');
    await assertDirectionAndLang(page, 'he');
    await expect(page.getByTestId('not-found-page')).toBeVisible();
    await expect(page.getByTestId('not-found-title')).toBeVisible();
    await assertNoRawI18nKeys(page);
    await assertNoHorizontalOverflow(page);

    await switchLanguage(page, 'en');
    await expect(page.getByTestId('not-found-title')).toContainText(/Page not found/i);
    await assertNoHorizontalOverflow(page);

    await page.getByTestId('not-found-home-link').click();
    await expect(page).toHaveURL(/\/login$/);
  });
});
