import { expect, test } from '@playwright/test';
import type { RouteCreateRequest } from '../src/app/api-client/models';
import { installMockApi } from './helpers/mock-api';
import {
  assertNoHorizontalOverflow,
  assertNoRawI18nKeys,
  clickMapAtOffset,
  globalLoadingOverlay,
  switchLanguage,
} from './helpers/ui-helpers';

test.describe('Admin area: guard, config, repository map, users, imports & playground (AC-38..AC-49, AC-77)', () => {
  test('redirects non-admin users away from /admin to /track-map (AC-38)', async ({ page }) => {
    await installMockApi(page, { initialUser: 'riderregular' });

    await page.goto('/admin/config');
    await expect(page).toHaveURL(/\/track-map$/);
    await expect(page.getByTestId('navbar-admin-link')).toHaveCount(0);
  });

  test('Admin Config validates bounds, persists updates, shows zero secrets, and never triggers global spinner (AC-46, AC-47, AC-49)', async ({
    page,
  }) => {
    const api = await installMockApi(page, { initialUser: 'adminsys' });
    await page.goto('/admin/config');
    await switchLanguage(page, 'en');

    await expect(page.getByTestId('admin-config-form')).toBeVisible();
    await expect(page.getByTestId('input-min-required-tracks')).toHaveValue('2');

    // Zero secrets rendered in config UI
    const pageText = await page.getByTestId('admin-config-page').innerText();
    expect(pageText).not.toMatch(/api_key|secret|password|smtp/i);

    // Invalid input (0 for min_required_tracks) triggers client validation banner and blocks PUT
    await page.getByTestId('input-min-required-tracks').fill('0');
    await page.getByTestId('config-save-btn').click();
    await expect(page.getByTestId('config-validation-banner')).toBeVisible();
    expect(api.getRequestsFor('/api/admin/config', 'PUT')).toHaveLength(0);

    // Valid update saves cleanly without global spinner
    await page.getByTestId('input-min-required-tracks').fill('4');
    await page.getByTestId('input-free-route-creations').fill('3');
    await page.getByTestId('config-save-btn').click();
    await expect(globalLoadingOverlay(page)).toHaveCount(0);
    await expect(page.getByTestId('config-save-success')).toBeVisible();

    const putReqs = api.getRequestsFor('/api/admin/config', 'PUT');
    expect(putReqs).toHaveLength(1);
    expect(api.adminConfig.min_required_tracks).toBe(4);
    expect(api.adminConfig.free_route_creations).toBe(3);

    await assertNoRawI18nKeys(page);
    await assertNoHorizontalOverflow(page);
  });

  test('Admin Repository Map loads tracks & points with global spinner, ETag 304 cache, and node coordinate popup (AC-39, AC-40, AC-49)', async ({
    page,
  }, testInfo) => {
    const api = await installMockApi(page, { initialUser: 'adminsys' });
    api.allow304 = testInfo.project.name !== 'mobile-ios-safari';
    api.adminMapDelayMs = 450;

    await page.goto('/admin/map');
    await switchLanguage(page, 'en');

    // Load all tracks -> triggers global loading overlay & renders stats
    await page.getByTestId('load-all-tracks-btn').click();
    await expect(globalLoadingOverlay(page)).toBeVisible();
    await expect(globalLoadingOverlay(page)).toHaveCount(0, { timeout: 10_000 });
    await expect(page.getByTestId('edges-status-chip')).toBeVisible();
    await expect(page.getByTestId('edges-cache-indicator')).toContainText(/fresh|live|loaded/i);

    // Second click sends If-None-Match ETag header and revalidates cache
    api.adminMapDelayMs = 0;
    await page.getByTestId('load-all-tracks-btn').click();
    await expect
      .poll(() => api.getRequestsFor('/api/admin/network/edges', 'GET').length)
      .toBe(2);
    const secondEdgeReq = api.getRequestsFor('/api/admin/network/edges', 'GET')[1];
    expect(secondEdgeReq.headers['if-none-match']).toBe(`"edges-rev-${api.graphRevision}"`);
    if (testInfo.project.name !== 'mobile-ios-safari') {
      // Playwright WebKit cannot fulfill mocked 304; Chromium verifies full 304 indicator too
      await expect(page.getByTestId('edges-cache-indicator')).toContainText(/cache|304|revalidat/i);
    }

    // Load all points with single centered node (32.6, 35.0) -> triggers global loading overlay
    api.adminSingleNode = true;
    api.adminMapDelayMs = 450;
    await page.getByTestId('load-all-points-btn').click();
    await expect(globalLoadingOverlay(page)).toBeVisible();
    await expect(globalLoadingOverlay(page)).toHaveCount(0, { timeout: 10_000 });
    await expect(page.getByTestId('nodes-status-chip')).toBeVisible();

    // Wait for Leaflet fitBounds animation to settle on node 501 (32.6, 35.0), then click center
    await page.waitForTimeout(450);
    await clickMapAtOffset(page, 0, 0);
    await expect(page.getByTestId('node-coordinate-popup')).toBeVisible();
    await expect(page.getByTestId('node-popup-lat')).toContainText('32.600000');
    await expect(page.getByTestId('node-popup-lng')).toContainText('35.000000');
    await expect(page.getByTestId('node-popup-ele')).toContainText('245.5');

    await page.getByTestId('close-node-popup-btn').click();
    await expect(page.getByTestId('node-coordinate-popup')).toHaveCount(0);
    await assertNoHorizontalOverflow(page);
  });

  test('Admin Users Directory shows strict 6 columns with zero secrets and no global spinner (AC-42, AC-49)', async ({
    page,
  }) => {
    await installMockApi(page, { initialUser: 'adminsys' });
    await page.goto('/admin/users');
    await switchLanguage(page, 'en');

    await expect(globalLoadingOverlay(page)).toHaveCount(0);
    const table = page.getByTestId('users-table');
    await expect(table).toBeVisible();
    await expect(table.locator('thead th')).toHaveCount(6);
    await expect(page.getByTestId('user-row-1')).toContainText('riderregular');
    await expect(page.getByTestId('user-row-4')).toContainText('adminsys');

    const tableText = await table.innerText();
    expect(tableText).not.toContain('Password123!');
    expect(tableText).not.toMatch(/password_hash|session_id/i);
    await assertNoRawI18nKeys(page);
    await assertNoHorizontalOverflow(page);
  });

  test('Admin Batch Imports triggers cloud & server imports, handles 409 conflict, without global spinner (AC-49, AC-77)', async ({
    page,
  }) => {
    const api = await installMockApi(page, { initialUser: 'adminsys' });
    await page.goto('/admin/imports');
    await switchLanguage(page, 'en');

    await page.getByTestId('import-cloud-btn').click();
    await expect(globalLoadingOverlay(page)).toHaveCount(0);
    await expect(page.getByTestId('batch-import-ack')).toBeVisible();
    await expect(page.getByTestId('ack-batch-id')).toContainText('batch-cloud-');
    await expect(page.getByTestId('ack-total-files')).toHaveText('12');

    await page.getByTestId('import-server-btn').click();
    await expect(page.getByTestId('ack-batch-id')).toContainText('batch-server-');
    await expect(page.getByTestId('ack-total-files')).toHaveText('7');

    // 409 conflict error feedback
    api.batchImportConflict = true;
    await page.getByTestId('import-cloud-btn').click();
    await expect(page.getByTestId('batch-import-error')).toBeVisible();
    await assertNoHorizontalOverflow(page);
  });

  test('Admin Route Playground sends include_diagnostics: true, shows diagnostics panel & global spinner (AC-38, AC-49)', async ({
    page,
  }) => {
    const api = await installMockApi(page, { initialUser: 'adminsys' });
    api.nextRouteBehaviors.push({ delayMs: 200 });

    await page.goto('/admin/playground');
    await switchLanguage(page, 'en');

    await expect(page.getByTestId('admin-exempt-badge')).toBeVisible();
    await page.getByTestId('playground-start-lat').fill('32.590000');
    await page.getByTestId('playground-start-lng').fill('34.990000');
    await page.getByTestId('playground-end-lat').fill('32.610000');
    await page.getByTestId('playground-end-lng').fill('35.010000');

    await page.getByTestId('playground-create-track-btn').click();
    await expect(globalLoadingOverlay(page)).toBeVisible();
    await expect(globalLoadingOverlay(page)).toHaveCount(0);

    await expect(page.getByTestId('playground-route-status')).toBeVisible();
    await expect(page.getByTestId('playground-diagnostics-panel')).toBeVisible();
    await expect(page.getByTestId('diag-algorithm')).toHaveText('pgr_dijkstra');
    await expect(page.getByTestId('diag-entry-node-id')).toHaveText('501');
    await expect(page.getByTestId('diag-exit-node-id')).toHaveText('502');
    await expect(page.getByTestId('diag-graph-revision')).toHaveText(String(api.graphRevision));

    const routeReq = api.getRequestsFor('/api/routes', 'POST').at(-1);
    expect((routeReq?.body as RouteCreateRequest).include_diagnostics).toBe(true);

    // Clear All resets form and diagnostics
    await page.getByTestId('playground-clear-all-btn').click();
    await expect(page.getByTestId('playground-start-lat')).toHaveValue('');
    await expect(page.getByTestId('playground-diagnostics-panel')).toHaveCount(0);
    await assertNoRawI18nKeys(page);
    await assertNoHorizontalOverflow(page);
  });
});
