import { expect, test } from '@playwright/test';
import { installMockApi } from './helpers/mock-api';
import {
  assertNoHorizontalOverflow,
  assertNoRawI18nKeys,
  clickMapAtOffset,
  switchLanguage,
} from './helpers/ui-helpers';

test.describe('Rate Trails mode, edge rating, disambiguation & map search (AC-74, AC-76, AC-87, AC-97, AC-104..AC-107)', () => {
  test('separates Plan Route vs Rate Trails modes, shows zoom-in & truncated hints, and saves edge rating with error retention', async ({
    page,
  }) => {
    const api = await installMockApi(page, { initialUser: 'riderregular' });
    await page.goto('/track-map');
    await switchLanguage(page, 'en');

    const modePlanBtn = page.locator('.ot-map-mode-btn').nth(0);
    const modeRateBtn = page.locator('.ot-map-mode-btn').nth(1);
    await expect(modePlanBtn).toHaveAttribute('aria-pressed', 'true');

    // Switch to Rate Trails mode -> fetches /api/network/edges
    await modeRateBtn.click();
    await expect(modeRateBtn).toHaveAttribute('aria-pressed', 'true');
    await expect.poll(() => api.getRequestsFor('/api/network/edges', 'GET').length).toBeGreaterThanOrEqual(1);

    // Clicking map in Rate Trails mode MUST NOT populate Start/Finish inputs (AC-74)
    await clickMapAtOffset(page, 0, 0);
    await expect(page.getByTestId('start-lat-input')).toHaveValue('');
    await expect(page.getByTestId('finish-lat-input')).toHaveValue('');

    // Single seeded edge 101 passes through default center (32.6, 35.0) -> opens rating dialog directly
    await expect(page.getByTestId('edge-rating-content')).toBeVisible();
    await expect(page.getByTestId('effective-difficulty')).toContainText('1.2');
    await expect(page.getByTestId('report-count')).toContainText('3');

    // Inject save error -> retains prior effective difficulty state & shows error (AC-76)
    api.edgeRatingSaveError = { status: 500, code: 'INTERNAL_ERROR' };
    await page.locator('ot-edge-rating-dialog [data-difficulty="3"]').click();
    await page.getByTestId('save-edge-rating-btn').click();
    await expect(page.getByTestId('rating-save-error')).toBeVisible();
    await expect(page.getByTestId('effective-difficulty')).toContainText('1.2');

    // Retry save -> succeeds and updates effective difficulty, own rating, and report count live
    await page.getByTestId('save-edge-rating-btn').click();
    await expect(page.getByTestId('rating-save-success')).toBeVisible();
    await expect(page.getByTestId('effective-difficulty')).toContainText('3.0');
    await expect(page.getByTestId('report-count')).toContainText('4');

    // Close dialog
    await page.locator('ot-edge-rating-dialog .ot-edge-rating__actions button').first().click();
    await expect(page.getByTestId('edge-rating-content')).toHaveCount(0);

    // Zoom out below minZoom (13 -> 12 -> 11), waiting for Leaflet zoom animation between clicks (AC-87)
    const zoomOutBtn = page.locator('.leaflet-control-zoom-out');
    await zoomOutBtn.click();
    await page.waitForTimeout(350);
    await zoomOutBtn.click();
    await expect(page.locator('.ot-map-zoom-hint')).toBeVisible();

    // Zoom back in with truncated: true -> shows truncated hint (AC-87)
    api.networkEdgesTruncated = true;
    const zoomInBtn = page.locator('.leaflet-control-zoom-in');
    await zoomInBtn.click();
    await page.waitForTimeout(350);
    await zoomInBtn.click();
    await expect(page.getByTestId('viewport-truncated-hint')).toBeVisible();

    await assertNoRawI18nKeys(page);
    await assertNoHorizontalOverflow(page);
  });

  test('shows nearby-edge disambiguation picker when multiple edges overlap at click/tap target and opens chosen edge rating (AC-97)', async ({
    page,
  }) => {
    await installMockApi(page, {
      initialUser: 'riderregular',
      networkEdges: [
        {
          edge_id: 201,
          avg_difficulty: 1.4,
          display_level: 1,
          report_count: 2,
          length_m: 800,
          points: [
            { lat: 32.6, lng: 34.994 },
            { lat: 32.6, lng: 35.006 },
          ],
        },
        {
          edge_id: 202,
          avg_difficulty: 2.8,
          display_level: 3,
          report_count: 6,
          length_m: 620,
          points: [
            { lat: 32.6003, lng: 34.994 },
            { lat: 32.6003, lng: 35.006 },
          ],
        },
      ],
    });

    await page.goto('/track-map');
    await switchLanguage(page, 'he');

    await page.locator('.ot-map-mode-btn').nth(1).click();
    await clickMapAtOffset(page, 0, 0);

    // Disambiguation picker opens with both candidates
    await expect(page.getByTestId('edge-disambiguation-list')).toBeVisible();
    await expect(page.locator('[data-testid="edge-disambiguation-list"] button[data-edge-id="201"]')).toBeVisible();
    await expect(page.locator('[data-testid="edge-disambiguation-list"] button[data-edge-id="202"]')).toBeVisible();

    // Choose edge 202 -> opens edge 202 rating dialog
    await page.locator('[data-testid="edge-disambiguation-list"] button[data-edge-id="202"]').click();
    await expect(page.getByTestId('edge-rating-content')).toBeVisible();
    await expect(page.getByTestId('effective-difficulty')).toContainText('2.8');
    await assertNoHorizontalOverflow(page);
  });

  test('map location search works in Hebrew & English without route entitlement, cancels stale requests, sets Start/Finish non-destructively, and handles empty/ambiguous/503/429 (AC-104..AC-107)', async ({
    page,
  }) => {
    // Logged in as rider_locked (NO route entitlement!) -> search MUST still work (AC-104)
    const api = await installMockApi(page, { initialUser: 'riderlocked' });
    await page.goto('/track-map');
    await expect(page.getByTestId('entitlement-lock-banner')).toBeVisible();

    const searchInput = page.locator('#ot-map-search-input');

    // Hebrew ambiguous search ("כרמל") -> returns 2 candidates with ambiguous hint (AC-104, AC-107)
    await searchInput.fill('כרמל');
    await expect(page.getByTestId('map-search-ambiguous')).toBeVisible();
    await expect(page.locator('[data-testid="map-search-results"] li')).toHaveCount(2);

    // Clicking a search result focuses the map & places temporary marker WITHOUT touching Start/Finish (AC-106)
    await page.locator('[data-place-id="place-carmel-1"]').click();
    await expect(page.getByTestId('map-search-selected')).toBeVisible();
    await expect(page.getByTestId('start-lat-input')).toHaveValue('');
    await expect(page.getByTestId('finish-lat-input')).toHaveValue('');

    // Explicitly click "Set as Start" -> populates Start coordinates (3-decimal display)
    await page.getByTestId('search-set-start').click();
    await expect(page.getByTestId('start-lat-input')).toHaveValue('32.725');
    await expect(page.getByTestId('start-lng-input')).toHaveValue('35.035');

    // Select second result and explicitly click "Set as Finish"
    await page.locator('[data-place-id="place-carmel-2"]').click();
    await page.getByTestId('search-set-finish').click();
    await expect(page.getByTestId('finish-lat-input')).toHaveValue('32.712');
    await expect(page.getByTestId('finish-lng-input')).toHaveValue('34.986');

    // Debounce & stale request cancellation (AC-105): slow first query superseded by fast second query
    api.searchHandler = (q) => {
      if (q === 'slow-query') {
        return {
          delayMs: 350,
          results: [
            {
              place_id: 'stale-1',
              display_name: 'Stale Location',
              lat: 31.0,
              lng: 35.0,
            },
          ],
        };
      }
      if (q === 'fast-query') {
        return {
          delayMs: 20,
          results: [
            {
              place_id: 'fresh-1',
              display_name: 'Fresh English Trailhead',
              lat: 31.5,
              lng: 35.1,
            },
          ],
        };
      }
      if (q === 'trigger-503') {
        return { status: 503, code: 'GEOCODING_PROVIDER_ERROR' };
      }
      if (q === 'trigger-429') {
        return { status: 429, code: 'GEOCODING_PROVIDER_QUOTA', retryAfterSeconds: 30 };
      }
      return null;
    };

    await switchLanguage(page, 'en');
    await searchInput.fill('slow-query');
    await searchInput.press('Enter');
    await searchInput.fill('fast-query');
    await searchInput.press('Enter');

    await expect(page.locator('[data-place-id="fresh-1"]')).toBeVisible();
    await page.waitForTimeout(400);
    // Stale result MUST NOT overwrite fresh result
    await expect(page.locator('[data-place-id="fresh-1"]')).toBeVisible();
    await expect(page.locator('[data-place-id="stale-1"]')).toHaveCount(0);

    // Empty state (AC-107)
    await searchInput.fill('nowhere-match');
    await searchInput.press('Enter');
    await expect(page.getByTestId('map-search-empty')).toBeVisible();

    // 503 unavailable error state + retry button (AC-107)
    await searchInput.fill('trigger-503');
    await searchInput.press('Enter');
    await expect(page.getByTestId('map-search-error')).toBeVisible();
    await expect(page.getByTestId('map-search-retry')).toBeVisible();

    // 429 quota/rate-limit error state (AC-107)
    await searchInput.fill('trigger-429');
    await searchInput.press('Enter');
    await expect(page.getByTestId('map-search-error')).toBeVisible();
    await assertNoRawI18nKeys(page);
    await assertNoHorizontalOverflow(page);
  });
});
