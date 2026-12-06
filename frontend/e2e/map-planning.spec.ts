import { readFile } from 'node:fs/promises';
import { expect, test } from '@playwright/test';
import type { RouteCreateRequest } from '../src/app/api-client/models';
import { installMockApi } from './helpers/mock-api';
import {
  assertDirectionAndLang,
  assertNoHorizontalOverflow,
  assertNoRawI18nKeys,
  clickMapAtOffset,
  globalLoadingOverlay,
  switchLanguage,
} from './helpers/ui-helpers';

test.describe('Track Map planning, GPX export, replay & Coming Soon (AC-16..AC-37, AC-49, AC-82, AC-88, AC-108)', () => {
  test('renders Leaflet canvas, respects geolocation granted vs denied, 3-click cycle, 3-decimal read-only display, full-precision submit & Clear All', async ({
    page,
  }) => {
    // Stub geolocation GRANTED to Tel Aviv area (32.109333, 34.855499) asynchronously after map mounts
    await page.addInitScript(() => {
      const stub = (success: PositionCallback) => {
        setTimeout(() => {
          success({
            coords: {
              latitude: 32.109333,
              longitude: 34.855499,
              accuracy: 10,
              altitude: null,
              altitudeAccuracy: null,
              heading: null,
              speed: null,
              toJSON: () => ({}),
            },
            timestamp: Date.now(),
            toJSON: () => ({}),
          });
        }, 80);
      };
      if (typeof Geolocation !== 'undefined' && Geolocation.prototype) {
        Object.defineProperty(Geolocation.prototype, 'getCurrentPosition', {
          configurable: true,
          writable: true,
          value: stub,
        });
      } else if (navigator.geolocation) {
        Object.defineProperty(navigator.geolocation, 'getCurrentPosition', {
          configurable: true,
          writable: true,
          value: stub,
        });
      }
    });

    const api = await installMockApi(page, { initialUser: 'riderregular' });
    await page.goto('/track-map');
    await assertDirectionAndLang(page, 'he');

    // Leaflet engine & container checks
    const mapCanvas = page.locator('.ot-map-canvas');
    await expect(mapCanvas).toHaveAttribute('data-map-engine', 'leaflet');
    await expect(mapCanvas).toHaveClass(/leaflet-container/);
    await expect.poll(() => api.tileRequestCount).toBeGreaterThan(0);

    // Difficulty legend displays levels 1, 2, 3 with exact frozen colors & external connector note
    await expect(page.locator('.ot-difficulty-legend [data-level="1"] .ot-difficulty-legend__swatch')).toHaveCSS(
      'background-color',
      'rgb(46, 125, 50)',
    );
    await expect(page.locator('.ot-difficulty-legend [data-level="2"] .ot-difficulty-legend__swatch')).toHaveCSS(
      'background-color',
      'rgb(239, 108, 0)',
    );
    await expect(page.locator('.ot-difficulty-legend [data-level="3"] .ot-difficulty-legend__swatch')).toHaveCSS(
      'background-color',
      'rgb(198, 40, 40)',
    );
    await expect(page.locator('.ot-difficulty-legend__item--external')).toBeVisible();

    // Inputs must be read-only
    const startLat = page.getByTestId('start-lat-input');
    const startLng = page.getByTestId('start-lng-input');
    const finishLat = page.getByTestId('finish-lat-input');
    const finishLng = page.getByTestId('finish-lng-input');
    await expect(startLat).toHaveAttribute('readonly', '');
    await expect(startLng).toHaveAttribute('readonly', '');
    await expect(finishLat).toHaveAttribute('readonly', '');
    await expect(finishLng).toHaveAttribute('readonly', '');

    // Create Track & Create GPX disabled initially
    const createBtn = page.getByTestId('create-track-btn');
    const gpxBtn = page.getByTestId('create-gpx-btn');
    await expect(createBtn).toBeDisabled();
    await expect(gpxBtn).toBeDisabled();

    // Wait for async geolocation pan to Tel Aviv (32.109, 34.855) to complete before clicking
    await page.waitForTimeout(300);

    // Click 1 -> sets Start near geolocated center (32.109, 34.855), formatted to 3 decimals
    await clickMapAtOffset(page, -30, -10);
    await expect(startLat).toHaveValue(/^32\.1\d{2}$/);
    await expect(startLng).toHaveValue(/^34\.8\d{2}$/);
    await expect(finishLat).toHaveValue('');
    await expect(createBtn).toBeDisabled();

    // Click 2 -> sets Finish near geolocated center, enables Create Track
    await clickMapAtOffset(page, 30, 15);
    await expect(finishLat).toHaveValue(/^32\.1\d{2}$/);
    await expect(finishLng).toHaveValue(/^34\.8\d{2}$/);
    await expect(createBtn).toBeEnabled();

    // Submit Create Track with slight delay so we verify global spinner (AC-23, AC-49)
    api.nextRouteBehaviors.push({ delayMs: 250 });
    await createBtn.click();
    await expect(globalLoadingOverlay(page)).toBeVisible();
    await expect(globalLoadingOverlay(page)).toHaveCount(0);

    // Full-precision coordinates were submitted to POST /api/routes (not rounded to 3 decimals)
    const routeReqs = api.getRequestsFor('/api/routes', 'POST');
    expect(routeReqs).toHaveLength(1);
    const routeBody = routeReqs[0].body as RouteCreateRequest;
    expect(Math.abs(routeBody.start_lat - Number(await startLat.inputValue()))).toBeLessThan(0.01);
    const hasHighPrecision =
      String(routeBody.start_lat).split('.')[1]?.length > 3 ||
      String(routeBody.start_lng).split('.')[1]?.length > 3;
    expect(hasHighPrecision).toBe(true);

    // Route drawn -> Leaflet canvas renderer active, Create GPX enabled; no excluded distance/duration/ETA metrics rendered (AC-32)
    await expect(mapCanvas.locator('canvas.leaflet-zoom-animated').first()).toBeVisible();
    await expect(gpxBtn).toBeEnabled();
    const panelText = await page.locator('.ot-map-panel').innerText();
    expect(panelText).not.toMatch(/\bETA\b|total distance|elevation gain/i);

    // 3rd click -> replaces Start, clears Finish, keeps previously rendered route (Create GPX stays enabled) (AC-19)
    await clickMapAtOffset(page, -15, 25);
    await expect(startLat).toHaveValue(/^32\.\d{3}$/);
    await expect(finishLat).toHaveValue('');
    await expect(createBtn).toBeDisabled();
    await expect(gpxBtn).toBeEnabled();

    // Clear All clears Start, Finish, route, search, and current location marker (AC-21)
    await page.getByTestId('clear-all-btn').click();
    await expect(startLat).toHaveValue('');
    await expect(startLng).toHaveValue('');
    await expect(finishLat).toHaveValue('');
    await expect(finishLng).toHaveValue('');
    await expect(createBtn).toBeDisabled();
    await expect(gpxBtn).toBeDisabled();

    // Ephemeral route check: reload starts fresh with empty coordinates and disabled GPX (AC-31)
    await page.reload();
    await expect(page.getByTestId('start-lat-input')).toHaveValue('');
    await expect(page.getByTestId('create-gpx-btn')).toBeDisabled();
    await assertNoRawI18nKeys(page);
    await assertNoHorizontalOverflow(page);
  });

  test('geolocation denied falls back silently to default Israel center (32.6, 35.0)', async ({
    page,
  }) => {
    await page.addInitScript(() => {
      const stub = (_success: PositionCallback, error?: PositionErrorCallback | null) => {
        error?.({
          code: 1,
          message: 'User denied Geolocation',
          PERMISSION_DENIED: 1,
          POSITION_UNAVAILABLE: 2,
          TIMEOUT: 3,
        });
      };
      if (typeof Geolocation !== 'undefined' && Geolocation.prototype) {
        Object.defineProperty(Geolocation.prototype, 'getCurrentPosition', {
          configurable: true,
          writable: true,
          value: stub,
        });
      } else if (navigator.geolocation) {
        Object.defineProperty(navigator.geolocation, 'getCurrentPosition', {
          configurable: true,
          writable: true,
          value: stub,
        });
      }
    });

    await installMockApi(page, { initialUser: 'riderregular' });
    await page.goto('/track-map');

    // Click center of map -> should land near default Israel center (32.600, 35.000)
    await clickMapAtOffset(page, 0, 0);
    await expect(page.getByTestId('start-lat-input')).toHaveValue(/^32\.6\d{2}|32\.59\d$/);
    await expect(page.getByTestId('start-lng-input')).toHaveValue(/^35\.0\d{2}|34\.99\d$/);
    await expect(page.getByTestId('route-error-banner')).toHaveCount(0);
  });

  test('locks Create Track when entitlement is denied and shows upload CTA (AC-22)', async ({
    page,
  }) => {
    await installMockApi(page, { initialUser: 'riderlocked' });
    await page.goto('/track-map');
    await switchLanguage(page, 'en');

    await expect(page.getByTestId('entitlement-lock-banner')).toBeVisible();
    await expect(page.getByTestId('entitlement-upload-cta')).toBeVisible();

    await clickMapAtOffset(page, -20, 0);
    await clickMapAtOffset(page, 20, 0);
    await expect(page.getByTestId('create-track-btn')).toBeDisabled();

    // Clicking CTA navigates to /my-tracks and auto-opens Upload Modal
    await page.getByTestId('entitlement-upload-cta').click();
    await expect(page).toHaveURL(/\/my-tracks/);
    await expect(page.getByTestId('upload-modal-body')).toBeVisible();
  });

  test('handles routing provider error / 429 cleanly with zero partial route and clears old route before recalc (AC-23, AC-29)', async ({
    page,
  }) => {
    const api = await installMockApi(page, { initialUser: 'riderregular' });
    await page.goto('/track-map');
    await switchLanguage(page, 'en');

    await clickMapAtOffset(page, -25, -10);
    await clickMapAtOffset(page, 25, 10);
    await page.getByTestId('create-track-btn').click();
    await expect(page.getByTestId('create-gpx-btn')).toBeEnabled();

    // Now simulate 429 rate-limit on a new route calculation -> old route cleared, error shown, GPX disabled
    await clickMapAtOffset(page, -15, -15);
    await clickMapAtOffset(page, 15, 15);
    api.nextRouteBehaviors.push({
      status: 429,
      code: 'RATE_LIMITED',
      retryAfterSeconds: 45,
    });
    await page.getByTestId('create-track-btn').click();

    await expect(page.getByTestId('route-error-banner')).toBeVisible();
    await expect(page.getByTestId('route-error-banner')).toContainText('45');
    await expect(page.getByTestId('create-gpx-btn')).toBeDisabled();
  });

  test('replays same request_id after lost HTTP response even when free allowance hits 0, then exports client-side GPX 1.1 with zero HTTP calls (AC-37, AC-82, AC-88)', async ({
    page,
  }) => {
    // Give rider_regular exactly 1 remaining free route creation
    const api = await installMockApi(page, {
      initialUser: 'riderregular',
      adminConfig: { free_route_creations: 1, min_required_tracks: 2 },
    });

    await page.goto('/track-map');
    await switchLanguage(page, 'en');
    await expect(page.getByTestId('entitlement-free-notice')).toContainText('1');

    await clickMapAtOffset(page, -25, 0);
    await clickMapAtOffset(page, 25, 0);

    // Server commits route & decrements allowance to 0, then response drops (network abort)
    api.nextRouteBehaviors.push({ commitBeforeAbort: true });
    await page.getByTestId('create-track-btn').click();

    await expect(page.getByTestId('route-error-banner')).toBeVisible();
    await expect(page.getByTestId('retry-route-btn')).toBeVisible();
    await expect(page.getByTestId('create-gpx-btn')).toBeDisabled();

    // Retry reuses the exact same request_id and replays with replayed: true
    await page.getByTestId('retry-route-btn').click();
    await expect(page.getByTestId('route-replayed-notice')).toBeVisible();
    await expect(page.getByTestId('create-gpx-btn')).toBeEnabled();

    const routeReqs = api.getRequestsFor('/api/routes', 'POST');
    expect(routeReqs).toHaveLength(2);
    const firstId = (routeReqs[0].body as RouteCreateRequest).request_id;
    const secondId = (routeReqs[1].body as RouteCreateRequest).request_id;
    expect(secondId).toBe(firstId);

    // Now user's free allowance is 0 -> entitlement lock banner appears, Create Track is locked,
    // BUT Create GPX MUST remain enabled for the already-generated route (AC-88)
    await expect(page.getByTestId('entitlement-lock-banner')).toBeVisible();
    await expect(page.getByTestId('create-track-btn')).toBeDisabled();
    await expect(page.getByTestId('create-gpx-btn')).toBeEnabled();

    // Export GPX -> verify zero HTTP requests, filename route.gpx, valid GPX 1.1 single <trkseg>, finite <ele> only (AC-37)
    api.clearRecordedRequests();
    const downloadPromise = page.waitForEvent('download');
    await page.getByTestId('create-gpx-btn').click();
    const download = await downloadPromise;
    expect(download.suggestedFilename()).toBe('route.gpx');
    expect(api.requests).toHaveLength(0);
    await expect(page.getByTestId('gpx-downloaded-notice')).toBeVisible();

    const downloadedPath = await download.path();
    expect(downloadedPath).toBeTruthy();
    const gpxXml = await readFile(downloadedPath!, 'utf-8');
    expect(gpxXml).toContain('<?xml version="1.0" encoding="UTF-8"?>');
    expect(gpxXml).toContain('version="1.1"');
    expect(gpxXml).toContain('xmlns="http://www.topografix.com/GPX/1/1"');
    expect(gpxXml.match(/<trkseg>/g)).toHaveLength(1);
    expect(gpxXml.match(/<\/trkseg>/g)).toHaveLength(1);
    expect(gpxXml).toContain('<ele>120.5</ele>');
    expect(gpxXml).toContain('<ele>215.2</ele>');
    expect(gpxXml).toContain('<ele>340.8</ele>');
    expect(gpxXml).not.toContain('<ele>null</ele>');
    expect(gpxXml).not.toContain('<ele>undefined</ele>');
    expect(gpxXml).not.toContain('<ele>NaN</ele>');
  });

  test('Coming Soon placeholders (Save Route, My Routes, Add Waypoint, AI Route Planner) invoke zero backend requests (AC-108)', async ({
    page,
  }) => {
    const api = await installMockApi(page, { initialUser: 'riderregular' });
    await page.goto('/track-map');
    await switchLanguage(page, 'en');

    // Generate a route first so Save Route placeholder becomes visible
    await clickMapAtOffset(page, -20, 0);
    await clickMapAtOffset(page, 20, 0);
    await page.getByTestId('create-track-btn').click();
    await expect(page.getByTestId('create-gpx-btn')).toBeEnabled();

    api.clearRecordedRequests();

    const comingSoonFeatures = [
      { key: 'my_routes', expectedText: /My Routes/i },
      { key: 'save_route', expectedText: /Save Route/i },
      { key: 'add_waypoint', expectedText: /Add Waypoint/i },
      { key: 'ai_route_planner', expectedText: /Multi-Stop AI Planning/i },
    ];

    for (const feature of comingSoonFeatures) {
      const container = page.locator(`[data-feature="${feature.key}"]`).first();
      await expect(container).toBeVisible();
      const trigger = container.locator('button.ot-coming-soon__trigger');
      await trigger.click();
      const tooltip = container.locator('.ot-coming-soon__tooltip');
      await expect(tooltip).toBeVisible();
      if (feature.key === 'ai_route_planner') {
        await expect(tooltip).toContainText(feature.expectedText);
      } else {
        await expect(container).toContainText(feature.expectedText);
        // Close tooltip before clicking next neighbor control
        await trigger.click();
        await expect(tooltip).toHaveCount(0);
      }
    }

    // Verify Hebrew tooltips too (still zero backend requests)
    await switchLanguage(page, 'he');
    await expect(page.locator('[data-feature="ai_route_planner"] .ot-coming-soon__tooltip')).toContainText(
      /Multi-Stop AI Planning/i,
    );

    // Filter out only PATCH /api/me/preferences triggered by language switch; no coming-soon calls
    const nonPrefRequests = api.requests.filter((r) => r.path !== '/api/me/preferences');
    expect(nonPrefRequests).toHaveLength(0);
  });
});
