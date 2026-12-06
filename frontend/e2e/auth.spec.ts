import { expect, test } from '@playwright/test';
import { installMockApi } from './helpers/mock-api';
import {
  assertDirectionAndLang,
  assertNoHorizontalOverflow,
  assertNoRawI18nKeys,
  globalLoadingOverlay,
  loginViaUi,
  switchLanguage,
} from './helpers/ui-helpers';

test.describe('Authentication, registration & multi-tab logout (AC-1..AC-15, AC-49)', () => {
  test('registration live 5-item checklist, duplicate errors, and successful registration without global spinner', async ({
    page,
  }) => {
    const api = await installMockApi(page);
    await page.goto('/register');
    await assertDirectionAndLang(page, 'he');

    const submitBtn = page.getByTestId('register-submit-btn');
    await expect(submitBtn).toBeDisabled();

    const checklistItems = page.locator('[data-testid="register-checklist"] li');
    await expect(checklistItems).toHaveCount(5);
    for (let i = 0; i < 5; i += 1) {
      await expect(checklistItems.nth(i)).toHaveAttribute('data-valid', 'false');
    }

    // Fill fields incrementally and verify each checklist item flips to valid live
    await page.getByTestId('register-first-name').fill('Amit');
    await expect(page.locator('[data-rule="first_name"]')).toHaveAttribute('data-valid', 'true');

    await page.getByTestId('register-last-name').fill('Shalev');
    await expect(page.locator('[data-rule="last_name"]')).toHaveAttribute('data-valid', 'true');

    await page.getByTestId('register-email').fill('invalid-email');
    await expect(page.locator('[data-rule="email"]')).toHaveAttribute('data-valid', 'false');
    await page.getByTestId('register-email').fill('rider@ontrack.local');
    await expect(page.locator('[data-rule="email"]')).toHaveAttribute('data-valid', 'true');

    await page.getByTestId('register-username').fill('riderregular');
    await expect(page.locator('[data-rule="username"]')).toHaveAttribute('data-valid', 'true');

    await page.getByTestId('register-password').fill('short');
    await expect(page.locator('[data-rule="password"]')).toHaveAttribute('data-valid', 'false');
    await expect(submitBtn).toBeDisabled();

    await page.getByTestId('register-password').fill('ValidPass123!');
    await expect(page.locator('[data-rule="password"]')).toHaveAttribute('data-valid', 'true');
    await expect(submitBtn).toBeEnabled();

    // Password visibility toggle
    await expect(page.getByTestId('register-password')).toHaveAttribute('type', 'password');
    await page.getByTestId('register-password-toggle').click();
    await expect(page.getByTestId('register-password')).toHaveAttribute('type', 'text');

    // Duplicate username error (USERNAME_TAKEN)
    await submitBtn.click();
    await expect(globalLoadingOverlay(page)).toHaveCount(0);
    await expect(page.getByTestId('register-server-error')).toBeVisible();
    const takenUserErr = await page.getByTestId('register-server-error').innerText();

    // Duplicate email error (EMAIL_TAKEN) — distinct localized error
    await page.getByTestId('register-username').fill('brandnewrider');
    await submitBtn.click();
    await expect(page.getByTestId('register-server-error')).toBeVisible();
    const takenEmailErr = await page.getByTestId('register-server-error').innerText();
    expect(takenEmailErr).not.toEqual(takenUserErr);

    // Switch to English and succeed
    await switchLanguage(page, 'en');
    await page.getByTestId('register-email').fill('brand_new@ontrack.local');
    await submitBtn.click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(globalLoadingOverlay(page)).toHaveCount(0);

    const registerReqs = api.getRequestsFor('/api/auth/register', 'POST');
    expect(registerReqs.length).toBe(3);
    await assertNoRawI18nKeys(page);
    await assertNoHorizontalOverflow(page);
  });

  test('login anti-enumeration shows identical error + support mailto for unknown user, wrong password, and inactive account', async ({
    page,
  }) => {
    await installMockApi(page);
    await page.goto('/login');
    await switchLanguage(page, 'en');

    const submitAndRead = async (username: string, password: string): Promise<string> => {
      await page.getByTestId('login-username').fill(username);
      await page.getByTestId('login-password').fill(password);
      await page.getByTestId('login-submit-btn').click();
      await expect(globalLoadingOverlay(page)).toHaveCount(0);
      await expect(page.getByTestId('login-error-banner')).toBeVisible();
      const supportLink = page.getByTestId('login-forgot-password-support');
      await expect(supportLink).toBeVisible();
      await expect(supportLink).toHaveAttribute('href', 'mailto:support@ontrack.test');
      return page.getByTestId('login-error-banner').locator('.ot-auth-alert__message').innerText();
    };

    const errUnknown = await submitAndRead('nonexistentuser', 'Password123!');
    const errWrongPass = await submitAndRead('riderregular', 'WrongPassword99!');
    const errInactive = await submitAndRead('riderinactive', 'Password123!');

    expect(errUnknown).toBe(errWrongPass);
    expect(errWrongPass).toBe(errInactive);
  });

  test('login updates navbar immediately with greeting, contribution badge, and role-gated Admin link', async ({
    page,
  }) => {
    await installMockApi(page);

    // Regular user login
    await loginViaUi(page, 'riderregular');
    await expect(page.getByTestId('navbar-user-greeting')).toContainText('Dana Levi');
    await expect(page.locator('ot-navbar ot-contribution-badge')).toBeVisible();
    await expect(page.getByTestId('navbar-admin-link')).toHaveCount(0);
    await assertNoRawI18nKeys(page);

    // Logout regular user
    await page.getByTestId('navbar-logout-btn').click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.getByTestId('navbar-user-greeting')).toHaveCount(0);

    // System admin login
    await loginViaUi(page, 'adminsys');
    await expect(page.getByTestId('navbar-user-greeting')).toContainText('Eyal Admin');
    await expect(page.getByTestId('navbar-admin-link')).toBeVisible();
  });

  test('multi-tab logout_pending clears all tabs, blocks reload restoration, and recovers on retry', async ({
    context,
  }) => {
    const api = await installMockApi(context, { initialUser: 'riderregular' });

    const tabA = await context.newPage();
    const tabB = await context.newPage();

    await tabA.goto('/track-map');
    await expect(tabA.getByTestId('navbar-user-greeting')).toBeVisible();

    await tabB.goto('/my-tracks');
    await expect(tabB.getByTestId('navbar-user-greeting')).toBeVisible();

    // Simulate backend outage on logout (and health down so auto-recovery doesn't race manual retry test)
    api.healthy = false;
    api.logoutFailMode = '503';
    await tabA.getByTestId('navbar-logout-btn').click();

    // Tab A clears local state, navigates to /login, shows logout_pending banner
    await expect(tabA).toHaveURL(/\/login$/);
    await expect(tabA.getByTestId('logout-pending-banner')).toBeVisible();
    await expect(tabA.getByTestId('login-local-logout-notice')).toBeVisible();
    await expect(globalLoadingOverlay(tabA)).toHaveCount(0);

    // Tab B receives cross-tab broadcast/storage event and redirects to /login too
    await expect(tabB).toHaveURL(/\/login$/);
    await expect(tabB.getByTestId('navbar-user-greeting')).toHaveCount(0);

    // Reloading Tab A MUST NOT restore the session even though backend still holds the session
    const meCountBefore = api.getRequestsFor('/api/auth/me', 'GET').length;
    await tabA.reload();
    await expect(tabA).toHaveURL(/\/login$/);
    await expect(tabA.getByTestId('logout-pending-banner')).toBeVisible();
    await expect(tabA.getByTestId('navbar-user-greeting')).toHaveCount(0);
    // Attempting to visit protected /track-map must redirect back to /login
    await tabA.goto('/track-map');
    await expect(tabA).toHaveURL(/\/login$/);
    await expect(tabA.getByTestId('logout-pending-banner')).toBeVisible();
    expect(api.getRequestsFor('/api/auth/me', 'GET').length).toBe(meCountBefore);

    // Recover server logout and click manual retry button
    api.healthy = true;
    api.logoutFailMode = 'none';
    await tabA.getByTestId('retry-pending-logout-btn').click();

    await expect(tabA.getByTestId('logout-pending-banner')).toHaveCount(0);
    await expect(tabA.getByTestId('logout-retry-feedback')).toBeVisible();
    expect(api.activeSessionId).toBeNull();

    const logoutReqs = api.getRequestsFor('/api/auth/logout', 'POST');
    expect(logoutReqs.length).toBeGreaterThanOrEqual(2);
    const lastBody = logoutReqs[logoutReqs.length - 1].body as { expected_session_id?: string };
    expect(lastBody.expected_session_id).toContain('sess-riderregular');

    await tabB.close();
  });
});
