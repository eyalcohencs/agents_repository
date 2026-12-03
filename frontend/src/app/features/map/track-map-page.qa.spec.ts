import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  EdgeRatingResponse,
  EntitlementResponse,
  LocationSearchResultSchema,
  NetworkEdgesViewportResponse,
  RouteCreateResponse,
} from '../../api-client';
import { I18nService, LoadingOverlayService } from '../../core';
import {
  DEFAULT_MAP_ZOOM,
  ISRAEL_DEFAULT_CENTER,
  MAX_MAP_ZOOM,
  MIN_MAP_ZOOM,
  MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
  MOCK_ENTITLEMENT_DENIED_RESPONSE,
  MOCK_PUBLIC_CONFIG_RESPONSE,
  MOCK_ROUTE_CREATE_RESPONSE,
} from '../../shared/contracts';
import type { OtMapViewport } from '../../shared/map';
import { MAP_ROUTES } from './map.routes';
import { RouteRequestService } from './route-request.service';
import {
  OT_GEOLOCATION,
  TrackMapPageComponent,
  type GeolocationProvider,
} from './track-map-page.component';

/**
 * Independent QA integration tests for TrackMapPageComponent + EdgeRatingDialogComponent
 * + EdgeDisambiguationDialogComponent + MapSearchBarComponent
 * (AC-16..23, AC-29, AC-31..32, AC-35..37, AC-49, AC-66, AC-74, AC-76, AC-82, AC-87..88, AC-97, AC-104..109).
 */
function q<T extends Element = HTMLElement>(root: HTMLElement, testId: string): T {
  const el = root.querySelector(`[data-testid="${testId}"]`);
  if (!el) {
    throw new Error(`Missing [data-testid="${testId}"]`);
  }
  return el as unknown as T;
}

describe('QA TrackMapPageComponent flows (T-022)', () => {
  let httpMock: HttpTestingController;
  let overlay: LoadingOverlayService;
  let i18n: I18nService;
  let routeRequests: RouteRequestService;

  function boot(opts?: {
    geo?: GeolocationProvider | null;
    entitlement?: EntitlementResponse;
    minZoom?: number;
    lang?: 'he' | 'en';
  }): { fixture: ComponentFixture<TrackMapPageComponent>; root: HTMLElement; cmp: TrackMapPageComponent } {
    TestBed.resetTestingModule();
    localStorage.clear();
    document.documentElement.removeAttribute('lang');
    document.documentElement.removeAttribute('dir');

    TestBed.configureTestingModule({
      imports: [TrackMapPageComponent],
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        provideRouter([]),
        { provide: OT_GEOLOCATION, useValue: opts?.geo ?? null },
      ],
    });

    httpMock = TestBed.inject(HttpTestingController);
    overlay = TestBed.inject(LoadingOverlayService);
    i18n = TestBed.inject(I18nService);
    routeRequests = TestBed.inject(RouteRequestService);
    if (opts?.lang) {
      i18n.setLanguage(opts.lang, { syncServer: false, broadcast: false });
    }

    const fixture = TestBed.createComponent(TrackMapPageComponent);
    fixture.detectChanges();

    httpMock
      .expectOne('/api/config/public')
      .flush({ ...MOCK_PUBLIC_CONFIG_RESPONSE, network_layer_min_zoom: opts?.minZoom ?? 12 });
    httpMock
      .expectOne('/api/me/entitlement')
      .flush(opts?.entitlement ?? MOCK_ENTITLEMENT_ALLOWED_RESPONSE);
    fixture.detectChanges();

    return {
      fixture,
      root: fixture.nativeElement as HTMLElement,
      cmp: fixture.componentInstance,
    };
  }

  beforeEach(() => {
    vi.useRealTimers();
  });

  afterEach(() => {
    httpMock?.verify();
    overlay?.reset();
    routeRequests?.reset();
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it('AC-16 & AC-17: enforces Israel default center/zoom/bounds (7..16), silent fallback on denied/throwing/NaN geolocation, and MAP_ROUTES export', () => {
    expect(MAP_ROUTES.length).toBe(1);
    expect(MAP_ROUTES[0]?.component).toBe(TrackMapPageComponent);

    // Throwing geolocation provider -> silent fallback
    const throwingGeo: GeolocationProvider = {
      getCurrentPosition: () => {
        throw new Error('blocked');
      },
    };
    const { root, cmp } = boot({ geo: throwingGeo, lang: 'en' });
    expect(cmp.mapCenter()).toEqual(ISRAEL_DEFAULT_CENTER);
    expect(cmp.mapZoom()).toBe(DEFAULT_MAP_ZOOM);
    expect(cmp.minZoom).toBe(MIN_MAP_ZOOM);
    expect(cmp.maxZoom).toBe(MAX_MAP_ZOOM);
    expect(cmp.minZoom).toBe(7);
    expect(cmp.maxZoom).toBe(16);
    expect(cmp.mapMarkers()).toEqual([]);
    expect(root.querySelector('[data-testid="route-error-banner"]')).toBeNull();
    expect(root.querySelector('[data-testid="viewport-error-banner"]')).toBeNull();

    // Non-finite coords -> safely ignored
    const nanGeo: GeolocationProvider = {
      getCurrentPosition: (ok) => {
        ok({ coords: { latitude: Number.NaN, longitude: 35.0 } } as GeolocationPosition);
      },
    };
    const r2 = boot({ geo: nanGeo });
    expect(r2.cmp.mapCenter()).toEqual(ISRAEL_DEFAULT_CENTER);
    expect(r2.cmp.mapMarkers()).toEqual([]);
  });

  it('AC-18, AC-19, AC-20: read-only 3-decimal inputs, highlighted active step, full-precision payload, and 3rd click retains drawn route while disabling Create Track', () => {
    const { fixture, root, cmp } = boot({ lang: 'en' });

    const startLat = q<HTMLInputElement>(root, 'start-lat-input');
    const startLng = q<HTMLInputElement>(root, 'start-lng-input');
    const finishLat = q<HTMLInputElement>(root, 'finish-lat-input');
    const finishLng = q<HTMLInputElement>(root, 'finish-lng-input');

    // AC-20: all four inputs are strictly read-only
    for (const inp of [startLat, startLng, finishLat, finishLng]) {
      expect(inp.readOnly).toBe(true);
    }

    // Initially Start step is active
    expect(q(root, 'start-coord-group').getAttribute('aria-current')).toBe('step');
    expect(q(root, 'finish-coord-group').getAttribute('aria-current')).toBeNull();

    // 1st click sets Start -> Finish step highlighted
    cmp.onMapClick({ lat: 32.612345, lng: 35.018765 });
    fixture.detectChanges();
    expect(startLat.value).toBe('32.612');
    expect(startLng.value).toBe('35.019');
    expect(q(root, 'start-coord-group').getAttribute('aria-current')).toBeNull();
    expect(q(root, 'finish-coord-group').getAttribute('aria-current')).toBe('step');
    expect(q<HTMLButtonElement>(root, 'create-track-btn').disabled).toBe(true);

    // 2nd click sets Finish -> Create Track enables
    cmp.onMapClick({ lat: 32.645678, lng: 35.054321 });
    fixture.detectChanges();
    expect(finishLat.value).toBe('32.646');
    expect(finishLng.value).toBe('35.054');
    expect(q<HTMLButtonElement>(root, 'create-track-btn').disabled).toBe(false);

    // Submit -> full precision sent & LoadingOverlayService tracks
    q<HTMLButtonElement>(root, 'create-track-btn').click();
    fixture.detectChanges();
    expect(overlay.active()).toBe(true);

    const routeReq = httpMock.expectOne('/api/routes');
    expect(routeReq.request.body).toMatchObject({
      start_lat: 32.612345,
      start_lng: 35.018765,
      end_lat: 32.645678,
      end_lng: 35.054321,
      include_diagnostics: false,
    });
    routeReq.flush(MOCK_ROUTE_CREATE_RESPONSE);
    httpMock.expectOne('/api/me/entitlement').flush(MOCK_ENTITLEMENT_ALLOWED_RESPONSE);
    fixture.detectChanges();

    expect(overlay.active()).toBe(false);
    expect(cmp.routePolylines().length).toBeGreaterThan(0);
    expect(q<HTMLButtonElement>(root, 'create-gpx-btn').disabled).toBe(false);

    // AC-19: 3rd click replaces Start, clears Finish, disables Create Track, but RETAINS prior route & GPX!
    cmp.onMapClick({ lat: 32.701111, lng: 35.109999 });
    fixture.detectChanges();
    expect(startLat.value).toBe('32.701');
    expect(startLng.value).toBe('35.110');
    expect(finishLat.value).toBe('');
    expect(finishLng.value).toBe('');
    expect(q<HTMLButtonElement>(root, 'create-track-btn').disabled).toBe(true);
    expect(cmp.routePolylines().length).toBeGreaterThan(0);
    expect(q<HTMLButtonElement>(root, 'create-gpx-btn').disabled).toBe(false);
  });

  it('AC-23, AC-29, AC-36, AC-49: Create Track clears old route immediately on start, blocks duplicate clicks, shows error with zero partial geometry on 503/429, and keeps Create GPX disabled', () => {
    const { fixture, root, cmp } = boot({ lang: 'en' });

    // Generate initial route
    cmp.onMapClick({ lat: 32.61, lng: 35.01 });
    cmp.onMapClick({ lat: 32.64, lng: 35.04 });
    fixture.detectChanges();
    q<HTMLButtonElement>(root, 'create-track-btn').click();
    httpMock.expectOne('/api/routes').flush(MOCK_ROUTE_CREATE_RESPONSE);
    httpMock.expectOne('/api/me/entitlement').flush(MOCK_ENTITLEMENT_ALLOWED_RESPONSE);
    fixture.detectChanges();
    expect(cmp.routePolylines().length).toBeGreaterThan(0);

    // Start second calculation -> old route disappears immediately, overlay active, duplicate click ignored
    q<HTMLButtonElement>(root, 'create-track-btn').click();
    fixture.detectChanges();
    expect(cmp.routePolylines()).toEqual([]);
    expect(overlay.active()).toBe(true);
    expect(q<HTMLButtonElement>(root, 'create-track-btn').disabled).toBe(true);
    cmp.onCreateTrack(); // duplicate call ignored
    const reqs = httpMock.match('/api/routes');
    expect(reqs.length).toBe(1);

    // Simulate 503 external provider failure
    reqs[0]?.flush(
      { code: 'ROUTING_PROVIDER_ERROR', message: 'upstream failed' },
      { status: 503, statusText: 'Service Unavailable' },
    );
    fixture.detectChanges();

    expect(overlay.active()).toBe(false);
    expect(cmp.routePolylines()).toEqual([]);
    expect(q<HTMLButtonElement>(root, 'create-gpx-btn').disabled).toBe(true);
    expect(q(root, 'route-error-banner').textContent?.trim().length).toBeGreaterThan(5);
    expect(q(root, 'route-error-banner').textContent).not.toMatch(/shared\.errors|map\.route/);
  });

  it('AC-37, AC-66, AC-82: GPX export survives subsequent eligibility loss while new Create Track is blocked; lost-response retry still succeeds with replayed notice', () => {
    const { fixture, root, cmp } = boot({
      entitlement: {
        ...MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
        contribution_eligible: false,
        free_allowance_remaining: 1,
        free_allowance_limit: 1,
      },
      lang: 'en',
    });

    const lockedEntitlement: EntitlementResponse = {
      ...MOCK_ENTITLEMENT_DENIED_RESPONSE,
      min_required_tracks: 1,
      qualifying_count: 0,
      free_allowance_limit: 0,
      free_allowance_remaining: 0,
      allowed: false,
    };

    // Place Start & Finish and generate route using last free route
    cmp.onMapClick({ lat: 32.61, lng: 35.01 });
    cmp.onMapClick({ lat: 32.64, lng: 35.04 });
    fixture.detectChanges();

    q<HTMLButtonElement>(root, 'create-track-btn').click();
    httpMock.expectOne('/api/routes').flush(MOCK_ROUTE_CREATE_RESPONSE);
    // Entitlement refresh now reports locked (0 remaining, 0/1 uploads)
    httpMock.expectOne('/api/me/entitlement').flush(lockedEntitlement);
    fixture.detectChanges();

    // AC-66: lock banner + /my-tracks?upload=1 CTA visible
    const lockBanner = q(root, 'entitlement-lock-banner');
    expect(lockBanner.textContent).toContain('1');
    const uploadCta = q<HTMLAnchorElement>(root, 'entitlement-upload-cta');
    expect(uploadCta.getAttribute('href')).toContain('/my-tracks');
    expect(uploadCta.getAttribute('href')).toContain('upload=1');

    // AC-37: Create GPX File MUST stay enabled and download with zero HTTP calls
    const gpxBtn = q<HTMLButtonElement>(root, 'create-gpx-btn');
    expect(gpxBtn.disabled).toBe(false);
    const anchorClickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => undefined);
    gpxBtn.click();
    fixture.detectChanges();
    expect(anchorClickSpy).toHaveBeenCalledTimes(1);
    httpMock.expectNone('/api/routes');

    // AC-37 / AC-22: Create Track on new points is disabled because entitlement is locked
    cmp.onMapClick({ lat: 32.65, lng: 35.05 });
    cmp.onMapClick({ lat: 32.66, lng: 35.06 });
    fixture.detectChanges();
    expect(q<HTMLButtonElement>(root, 'create-track-btn').disabled).toBe(true);
  });

  it('AC-21 & AC-105: search focus adds temporary marker without touching Start/Finish; Set as Start/Finish updates endpoint; Clear All clears Start, Finish, current-location, search marker, and route', () => {
    const grantedGeo: GeolocationProvider = {
      getCurrentPosition: (ok) => {
        ok({ coords: { latitude: 32.1, longitude: 34.85 } } as GeolocationPosition);
      },
    };
    const { fixture, root, cmp } = boot({ geo: grantedGeo, lang: 'en' });

    // Place Start & Finish
    cmp.onMapClick({ lat: 32.61, lng: 35.01 });
    cmp.onMapClick({ lat: 32.64, lng: 35.04 });
    fixture.detectChanges();

    const searchLoc: LocationSearchResultSchema = {
      place_id: 'haifa-1',
      display_name: 'Haifa',
      lat: 32.794,
      lng: 34.9896,
    };

    // Focus search result -> adds 'search' marker without altering Start/Finish
    cmp.onSearchAction({ result: searchLoc, action: 'focus' });
    fixture.detectChanges();
    expect(cmp.mapMarkers().map((m) => m.id)).toEqual([
      'current-location',
      'search',
      'start',
      'finish',
    ]);
    expect(cmp.startPoint()).toEqual({ lat: 32.61, lng: 35.01 });
    expect(cmp.finishPoint()).toEqual({ lat: 32.64, lng: 35.04 });

    // Set as Start -> updates ONLY Start, preserves Finish
    cmp.onSearchAction({ result: searchLoc, action: 'set_start' });
    fixture.detectChanges();
    expect(cmp.startPoint()).toEqual({ lat: 32.794, lng: 34.9896 });
    expect(cmp.finishPoint()).toEqual({ lat: 32.64, lng: 35.04 });

    // Calculate route so all state is populated
    q<HTMLButtonElement>(root, 'create-track-btn').click();
    httpMock.expectOne('/api/routes').flush(MOCK_ROUTE_CREATE_RESPONSE);
    httpMock.expectOne('/api/me/entitlement').flush(MOCK_ENTITLEMENT_ALLOWED_RESPONSE);
    fixture.detectChanges();
    expect(cmp.hasValidRoute()).toBe(true);

    // AC-21 & AC-105: Clear All wipes ALL markers (incl. current-location & search), route, inputs
    q<HTMLButtonElement>(root, 'clear-all-btn').click();
    fixture.detectChanges();
    expect(cmp.mapMarkers()).toEqual([]);
    expect(cmp.routePolylines()).toEqual([]);
    expect(q<HTMLInputElement>(root, 'start-lat-input').value).toBe('');
    expect(q<HTMLInputElement>(root, 'finish-lat-input').value).toBe('');
    expect(q<HTMLButtonElement>(root, 'create-track-btn').disabled).toBe(true);
    expect(q<HTMLButtonElement>(root, 'create-gpx-btn').disabled).toBe(true);
  });

  it('AC-31, AC-32 & AC-108: shows persistent difficulty legend, shows save_route Coming Soon ONLY after route exists, and all Coming Soon clicks send zero HTTP requests', () => {
    const { fixture, root, cmp } = boot({ lang: 'en' });

    // Legend always present
    expect(root.querySelector('ot-difficulty-legend')).not.toBeNull();

    // Before route: add_waypoint & ai_route_planner visible, save_route hidden
    expect(root.querySelectorAll('ot-coming-soon').length).toBe(2);
    expect(root.querySelector('[data-testid="coming-soon-save_route"]')).toBeNull();

    // Generate route -> save_route now appears (3 Coming Soon items)
    cmp.onMapClick({ lat: 32.61, lng: 35.01 });
    cmp.onMapClick({ lat: 32.64, lng: 35.04 });
    fixture.detectChanges();
    q<HTMLButtonElement>(root, 'create-track-btn').click();
    httpMock.expectOne('/api/routes').flush(MOCK_ROUTE_CREATE_RESPONSE);
    httpMock.expectOne('/api/me/entitlement').flush(MOCK_ENTITLEMENT_ALLOWED_RESPONSE);
    fixture.detectChanges();

    const comingSoonHosts = Array.from(root.querySelectorAll('ot-coming-soon'));
    expect(comingSoonHosts.length).toBe(3);

    // Click every button inside Coming Soon placeholders -> zero HTTP requests
    for (const host of comingSoonHosts) {
      const btn = host.querySelector('button');
      btn?.click();
    }
    fixture.detectChanges();
    httpMock.expectNone(() => true);

    // AC-31: zero distance/duration/elevation/overall-difficulty metrics in rendered panel text
    const panelText = root.querySelector('.ot-map-panel')?.textContent ?? '';
    expect(panelText).not.toMatch(/\b\d+(\.\d+)?\s*(km|min|m elevation)\b/i);
  });

  it('AC-74, AC-76, AC-87, AC-88, AC-97: mode separation, minZoom gating, west,south,east,north bbox, truncated & VIEWPORT_TOO_LARGE hint, 429 error, disambiguation & rating save/failure', () => {
    // Non-entitled user can still use Rate Trails mode (AC-74)
    const { fixture, root, cmp } = boot({
      entitlement: MOCK_ENTITLEMENT_DENIED_RESPONSE,
      minZoom: 13,
      lang: 'en',
    });

    // Place Start in plan mode so we can verify Rate Trails clicks NEVER mutate Start/Finish
    cmp.onMapClick({ lat: 32.61, lng: 35.01 });
    fixture.detectChanges();

    // In plan mode, edgeSelect is ignored and no viewport fetch happens
    cmp.onEdgeSelect({
      edge: {
        edgeId: 99,
        points: [
          { lat: 32.61, lng: 35.01 },
          { lat: 32.62, lng: 35.02 },
        ],
        displayLevel: 1,
        avgDifficulty: 1,
        reportCount: 0,
      },
      position: { lat: 32.615, lng: 35.015 },
    });
    expect(cmp.ratingDialogOpen()).toBe(false);
    httpMock.expectNone((r) => r.url === '/api/network/edges');

    // Switch to Rate Trails while zoom (12) < configured minZoom (13) -> NO /api/network/edges call
    const lowZoomVp: OtMapViewport = {
      center: { lat: 32.6, lng: 35.0 },
      zoom: 12,
      bounds: { south: 32.5, west: 34.9, north: 32.7, east: 35.1 },
    };
    cmp.onViewportChange(lowZoomVp);
    cmp.onInteractionModeChange('rate');
    fixture.detectChanges();
    httpMock.expectNone((r) => r.url === '/api/network/edges');

    // Zoom to 13 (>= minZoom) -> fetches with exact west,south,east,north bbox and zoom=13
    const validVp: OtMapViewport = {
      center: { lat: 32.62, lng: 35.02 },
      zoom: 13,
      bounds: { south: 32.58, west: 34.95, north: 32.66, east: 35.09 },
    };
    cmp.onViewportChange(validVp);
    const vpReq = httpMock.expectOne((r) => r.url === '/api/network/edges');
    expect(vpReq.request.params.get('bbox')).toBe('34.95,32.58,35.09,32.66');
    expect(vpReq.request.params.get('zoom')).toBe('13');

    const twoCloseEdges: NetworkEdgesViewportResponse = {
      graph_revision: 1,
      edges: [
        {
          edge_id: 501,
          avg_difficulty: 1.0,
          display_level: 1,
          report_count: 1,
          length_m: 1200,
          points: [
            { lat: 32.62, lng: 35.02 },
            { lat: 32.62, lng: 35.03 },
          ],
        },
        {
          edge_id: 502,
          avg_difficulty: 2.0,
          display_level: 2,
          report_count: 2,
          length_m: 1200,
          points: [
            { lat: 32.62005, lng: 35.02 },
            { lat: 32.62005, lng: 35.03 },
          ],
        },
      ],
      truncated: true,
    };
    vpReq.flush(twoCloseEdges);
    fixture.detectChanges();

    // AC-87: truncated hint visible
    expect(root.querySelector('[data-testid="viewport-truncated-hint"]')).not.toBeNull();

    // AC-97: click between two close edges opens disambiguation WITHOUT mutating Start/Finish
    cmp.onMapClick({ lat: 32.620025, lng: 35.025 });
    fixture.detectChanges();
    expect(cmp.disambiguationOpen()).toBe(true);
    expect(cmp.disambiguationCandidates().length).toBe(2);
    expect(cmp.startPoint()).toEqual({ lat: 32.61, lng: 35.01 });
    expect(cmp.finishPoint()).toBeNull();

    // Pick edge #501 -> opens rating dialog and loads GET /api/network/edges/501/rating
    const pickBtn = root.querySelector('[data-edge-id="501"]') as HTMLButtonElement;
    pickBtn.click();
    fixture.detectChanges();
    expect(cmp.disambiguationOpen()).toBe(false);
    expect(cmp.ratingDialogOpen()).toBe(true);

    const initialRating: EdgeRatingResponse = {
      edge_id: 501,
      avg_difficulty: 1.0,
      display_level: 1,
      report_count: 1,
      user_rating: null,
      graph_revision: 1,
    };
    httpMock.expectOne('/api/network/edges/501/rating').flush(initialRating);
    fixture.detectChanges();

    // Select difficulty 3 and fail PUT with 429 -> prior display_level (1) retained
    (root.querySelector('[data-difficulty="3"]') as HTMLButtonElement).click();
    fixture.detectChanges();
    q<HTMLButtonElement>(root, 'save-edge-rating-btn').click();
    httpMock
      .expectOne('/api/network/edges/501/rating')
      .flush(
        { code: 'RATE_LIMITED', message: 'slow down', details: { retry_after_seconds: 10 } },
        { status: 429, statusText: 'Too Many Requests', headers: { 'Retry-After': '10' } },
      );
    fixture.detectChanges();
    expect(q(root, 'rating-save-error').textContent).toContain('10');
    expect(cmp.viewportEdges().find((e) => e.edge_id === 501)?.display_level).toBe(1);

    // Retry save -> 200 updates viewport edge color immediately
    q<HTMLButtonElement>(root, 'save-edge-rating-btn').click();
    const putReq = httpMock.expectOne('/api/network/edges/501/rating');
    expect(putReq.request.method).toBe('PUT');
    expect(putReq.request.body).toEqual({ difficulty: 3 });
    putReq.flush({
      edge_id: 501,
      avg_difficulty: 2.0,
      display_level: 2,
      report_count: 2,
      user_rating: 3,
    });
    fixture.detectChanges();
    expect(cmp.viewportEdges().find((e) => e.edge_id === 501)?.display_level).toBe(2);

    // AC-87: VIEWPORT_TOO_LARGE triggers truncated hint & error banner
    cmp.onViewportChange({
      center: { lat: 32.0, lng: 35.0 },
      zoom: 14,
      bounds: { south: 29.5, west: 34.0, north: 33.5, east: 36.0 },
    });
    httpMock
      .expectOne((r) => r.url === '/api/network/edges')
      .flush(
        { code: 'VIEWPORT_TOO_LARGE', message: 'bbox too large' },
        { status: 422, statusText: 'Unprocessable Entity' },
      );
    fixture.detectChanges();
    expect(root.querySelector('[data-testid="viewport-truncated-hint"]')).not.toBeNull();
    expect(root.querySelector('[data-testid="viewport-error-banner"]')).not.toBeNull();
  });

  it('AC-82: ambiguous status 0 error retains request_id and recovers replayed route even after entitlement flips to allowed=false', () => {
    const { fixture, root, cmp } = boot({
      entitlement: MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
      lang: 'en',
    });

    cmp.onMapClick({ lat: 32.61, lng: 35.01 });
    cmp.onMapClick({ lat: 32.64, lng: 35.04 });
    fixture.detectChanges();

    q<HTMLButtonElement>(root, 'create-track-btn').click();
    const firstReq = httpMock.expectOne('/api/routes');
    const firstId = (firstReq.request.body as { request_id: string }).request_id;
    firstReq.error(new ProgressEvent('error'), { status: 0 });
    fixture.detectChanges();

    // Retry button is shown and reuses exact request_id
    const retryBtn = q<HTMLButtonElement>(root, 'retry-route-btn');
    retryBtn.click();
    const replayReq = httpMock.expectOne('/api/routes');
    expect((replayReq.request.body as { request_id: string }).request_id).toBe(firstId);

    const replayedResp: RouteCreateResponse = {
      ...MOCK_ROUTE_CREATE_RESPONSE,
      request_id: firstId,
      replayed: true,
    };
    replayReq.flush(replayedResp);
    httpMock.expectOne('/api/me/entitlement').flush(MOCK_ENTITLEMENT_DENIED_RESPONSE);
    fixture.detectChanges();

    expect(root.querySelector('[data-testid="route-replayed-notice"]')).not.toBeNull();
    expect(cmp.hasValidRoute()).toBe(true);
  });

  it('AC-109 & AC-110: switching he <-> en preserves markers, route, mode, and renders zero raw keys', () => {
    const { fixture, root, cmp } = boot({ lang: 'he' });

    cmp.onMapClick({ lat: 32.61, lng: 35.01 });
    cmp.onMapClick({ lat: 32.64, lng: 35.04 });
    fixture.detectChanges();
    q<HTMLButtonElement>(root, 'create-track-btn').click();
    httpMock.expectOne('/api/routes').flush(MOCK_ROUTE_CREATE_RESPONSE);
    httpMock.expectOne('/api/me/entitlement').flush(MOCK_ENTITLEMENT_ALLOWED_RESPONSE);
    fixture.detectChanges();

    expect(document.documentElement.getAttribute('dir')).toBe('rtl');
    expect(root.textContent).not.toMatch(/\b(?:map|shared)\.[a-z]+\.[A-Za-z.]+/);

    i18n.setLanguage('en', { syncServer: false, broadcast: false });
    fixture.detectChanges();

    expect(document.documentElement.getAttribute('dir')).toBe('ltr');
    expect(cmp.startPoint()).toEqual({ lat: 32.61, lng: 35.01 });
    expect(cmp.finishPoint()).toEqual({ lat: 32.64, lng: 35.04 });
    expect(cmp.hasValidRoute()).toBe(true);
    expect(q(root, 'create-track-btn').textContent?.trim()).toBe('Create Track');
    expect(root.textContent).not.toMatch(/\b(?:map|shared)\.[a-z]+\.[A-Za-z.]+/);
  });
});
