import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  EdgeRatingResponse,
  EntitlementResponse,
  NetworkEdgesViewportResponse,
} from '../../api-client';
import { I18nService, LoadingOverlayService } from '../../core';
import {
  ISRAEL_DEFAULT_CENTER,
  MOCK_EDGE_RATING_RESPONSE,
  MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
  MOCK_ENTITLEMENT_DENIED_RESPONSE,
  MOCK_LOCATION_SEARCH_RESPONSE_HE,
  MOCK_NETWORK_EDGES_VIEWPORT_RESPONSE,
  MOCK_PUBLIC_CONFIG_RESPONSE,
  MOCK_ROUTE_CREATE_RESPONSE,
} from '../../shared/contracts';
import {
  OT_GEOLOCATION,
  TrackMapPageComponent,
  type GeolocationProvider,
} from './track-map-page.component';

describe('TrackMapPageComponent (AC-16..23, AC-29, AC-31..32, AC-35..37, AC-49, AC-66, AC-74, AC-76, AC-82, AC-87..88, AC-97, AC-104..109)', () => {
  let httpMock: HttpTestingController;
  let loadingOverlay: LoadingOverlayService;
  let i18n: I18nService;

  function configure(geoProvider: GeolocationProvider | null = null): void {
    localStorage.clear();
    TestBed.configureTestingModule({
      imports: [TrackMapPageComponent],
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        provideRouter([]),
        { provide: OT_GEOLOCATION, useValue: geoProvider },
      ],
    });
    httpMock = TestBed.inject(HttpTestingController);
    loadingOverlay = TestBed.inject(LoadingOverlayService);
    i18n = TestBed.inject(I18nService);
  }

  function flushInitRequests(
    entitlement: EntitlementResponse = MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
    minZoom = 12,
  ): void {
    httpMock
      .expectOne('/api/config/public')
      .flush({ ...MOCK_PUBLIC_CONFIG_RESPONSE, network_layer_min_zoom: minZoom });
    httpMock.expectOne('/api/me/entitlement').flush(entitlement);
  }

  beforeEach(() => {
    vi.useRealTimers();
  });

  afterEach(() => {
    httpMock.verify();
    loadingOverlay.reset();
    vi.restoreAllMocks();
  });

  it('centers on granted geolocation with current-location marker and falls back silently when denied (AC-16, AC-17)', () => {
    const grantedGeo: GeolocationProvider = {
      getCurrentPosition: (success) => {
        success({
          coords: {
            latitude: 32.1,
            longitude: 34.85,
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
      },
    };
    configure(grantedGeo);
    const fixture = TestBed.createComponent(TrackMapPageComponent);
    fixture.detectChanges();
    flushInitRequests();
    fixture.detectChanges();

    expect(fixture.componentInstance.mapCenter()).toEqual({ lat: 32.1, lng: 34.85 });
    expect(fixture.componentInstance.mapMarkers()).toContainEqual(
      expect.objectContaining({ id: 'current-location', kind: 'custom' }),
    );

    TestBed.resetTestingModule();

    // Denied geolocation -> stays at Israel default silently with zero error banner
    const deniedGeo: GeolocationProvider = {
      getCurrentPosition: (_success, error) => {
        error?.({
          code: 1,
          message: 'User denied Geolocation',
          PERMISSION_DENIED: 1,
          POSITION_UNAVAILABLE: 2,
          TIMEOUT: 3,
        });
      },
    };
    configure(deniedGeo);
    const fixture2 = TestBed.createComponent(TrackMapPageComponent);
    fixture2.detectChanges();
    flushInitRequests();
    fixture2.detectChanges();

    expect(fixture2.componentInstance.mapCenter()).toEqual(ISRAEL_DEFAULT_CENTER);
    expect(
      fixture2.componentInstance.mapMarkers().some((m) => m.id === 'current-location'),
    ).toBe(false);
    expect(fixture2.nativeElement.querySelector('[data-testid="route-error-banner"]')).toBeNull();
  });

  it('handles 3-click Start/Finish selection, 3-decimal read-only inputs, full-precision route submit, zero metrics, GPX export, and Clear All (AC-18..23, AC-31..32, AC-35..37, AC-49, AC-108)', () => {
    configure(null);
    const fixture = TestBed.createComponent(TrackMapPageComponent);
    fixture.detectChanges();
    flushInitRequests(MOCK_ENTITLEMENT_ALLOWED_RESPONSE);
    fixture.detectChanges();

    const comp = fixture.componentInstance;
    const el = fixture.nativeElement as HTMLElement;

    // Persistent difficulty legend with external connector note (AC-32)
    expect(el.querySelector('ot-difficulty-legend')).not.toBeNull();

    // Coming Soon controls: add_waypoint & ai_route_planner visible, save_route hidden before route (AC-108)
    expect(el.querySelector('ot-coming-soon[featurekey="save_route"]')).toBeNull();
    expect(el.querySelector('ot-coming-soon[featurekey="add_waypoint"]')).not.toBeNull();
    expect(el.querySelector('ot-coming-soon[featurekey="ai_route_planner"]')).not.toBeNull();

    // Initially Start highlighted, Create Track & Create GPX disabled
    expect(comp.nextRequiredStep()).toBe('start');
    const createBtn = el.querySelector('[data-testid="create-track-btn"]') as HTMLButtonElement;
    const gpxBtn = el.querySelector('[data-testid="create-gpx-btn"]') as HTMLButtonElement;
    expect(createBtn.disabled).toBe(true);
    expect(gpxBtn.disabled).toBe(true);

    // Coordinate inputs are readonly (AC-20)
    const startLatInput = el.querySelector('[data-testid="start-lat-input"]') as HTMLInputElement;
    const startLngInput = el.querySelector('[data-testid="start-lng-input"]') as HTMLInputElement;
    const finishLatInput = el.querySelector('[data-testid="finish-lat-input"]') as HTMLInputElement;
    const finishLngInput = el.querySelector('[data-testid="finish-lng-input"]') as HTMLInputElement;
    expect(startLatInput.readOnly).toBe(true);
    expect(finishLatInput.readOnly).toBe(true);

    // 1st click sets Start (3-decimal display, full precision stored)
    comp.onMapClick({ lat: 32.612345, lng: 35.018765 });
    fixture.detectChanges();
    expect(startLatInput.value).toBe('32.612');
    expect(startLngInput.value).toBe('35.019');
    expect(comp.nextRequiredStep()).toBe('finish');
    expect(createBtn.disabled).toBe(true);

    // 2nd click sets Finish -> Create Track enabled
    comp.onMapClick({ lat: 32.645678, lng: 35.054321 });
    fixture.detectChanges();
    expect(finishLatInput.value).toBe('32.646');
    expect(finishLngInput.value).toBe('35.054');
    expect(createBtn.disabled).toBe(false);

    // Click Create Track -> LoadingOverlay active + full precision sent (AC-23, AC-49)
    createBtn.click();
    fixture.detectChanges();
    expect(loadingOverlay.active()).toBe(true);

    const routeReq = httpMock.expectOne('/api/routes');
    expect(routeReq.request.body.start_lat).toBe(32.612345);
    expect(routeReq.request.body.start_lng).toBe(35.018765);
    expect(routeReq.request.body.end_lat).toBe(32.645678);
    expect(routeReq.request.body.end_lng).toBe(35.054321);
    routeReq.flush(MOCK_ROUTE_CREATE_RESPONSE);

    // Entitlement refresh simulates eligibility lost afterward (e.g. last free route used, AC-37)
    httpMock.expectOne('/api/me/entitlement').flush(MOCK_ENTITLEMENT_DENIED_RESPONSE);
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(false);
    expect(comp.hasValidRoute()).toBe(true);
    // AC-37: Create GPX remains enabled even though entitlement is now allowed: false!
    expect(gpxBtn.disabled).toBe(false);
    expect(createBtn.disabled).toBe(true);
    // AC-108: Save Route Coming Soon now visible after route generated
    expect(el.querySelector('ot-coming-soon[featurekey="save_route"]')).not.toBeNull();
    // Clicking Coming Soon controls sends zero HTTP calls (verified by httpMock.verify in afterEach)
    const comingSoonButtons = el.querySelectorAll('.ot-coming-soon__trigger') as NodeListOf<HTMLButtonElement>;
    comingSoonButtons.forEach((btn) => btn.click());
    fixture.detectChanges();

    // AC-35: Client-side GPX download sends zero HTTP requests
    const origCreateUrl = URL.createObjectURL;
    const origRevokeUrl = URL.revokeObjectURL;
    const createUrlSpy = vi.fn().mockReturnValue('blob:gpx-test');
    const revokeUrlSpy = vi.fn();
    URL.createObjectURL = createUrlSpy;
    URL.revokeObjectURL = revokeUrlSpy;
    try {
      gpxBtn.click();
      fixture.detectChanges();
      expect(createUrlSpy).toHaveBeenCalledOnce();
      expect(revokeUrlSpy).toHaveBeenCalledWith('blob:gpx-test');
    } finally {
      URL.createObjectURL = origCreateUrl;
      URL.revokeObjectURL = origRevokeUrl;
    }

    // AC-19: 3rd click resets Start to new point & clears Finish while RETAINING drawn route
    comp.onMapClick({ lat: 32.701, lng: 35.082 });
    fixture.detectChanges();
    expect(comp.startPoint()).toEqual({ lat: 32.701, lng: 35.082 });
    expect(comp.finishPoint()).toBeNull();
    expect(comp.hasValidRoute()).toBe(true);
    expect(createBtn.disabled).toBe(true);

    // AC-21: Clear All clears Start, Finish, route, search marker, geolocation, disables Create Track & GPX
    comp.onSearchAction({
      result: MOCK_LOCATION_SEARCH_RESPONSE_HE.results[0],
      action: 'focus',
    });
    fixture.detectChanges();
    expect(comp.mapMarkers().some((m) => m.kind === 'search')).toBe(true);

    const clearBtn = el.querySelector('[data-testid="clear-all-btn"]') as HTMLButtonElement;
    clearBtn.click();
    fixture.detectChanges();

    expect(comp.startPoint()).toBeNull();
    expect(comp.finishPoint()).toBeNull();
    expect(comp.mapMarkers()).toHaveLength(0);
    expect(comp.hasValidRoute()).toBe(false);
    expect(createBtn.disabled).toBe(true);
    expect(gpxBtn.disabled).toBe(true);
  });

  it('shows entitlement lock banner with /my-tracks?upload=1 CTA and allows retryable request_id even when entitlement is locked (AC-66, AC-82)', () => {
    configure(null);
    const fixture = TestBed.createComponent(TrackMapPageComponent);
    fixture.detectChanges();

    const freeOneRemaining: EntitlementResponse = {
      ...MOCK_ENTITLEMENT_DENIED_RESPONSE,
      allowed: true,
      reason: null,
      free_allowance_limit: 1,
      free_allowance_remaining: 1,
    };
    flushInitRequests(freeOneRemaining);
    fixture.detectChanges();

    const comp = fixture.componentInstance;
    comp.onMapClick({ lat: 32.731, lng: 35.018 });
    comp.onMapClick({ lat: 32.685, lng: 35.062 });
    fixture.detectChanges();

    // First Create Track attempt suffers dropped HTTP connection (status 0)
    comp.onCreateTrack();
    const req1 = httpMock.expectOne('/api/routes');
    const logicalId = req1.request.body.request_id as string;
    req1.error(new ProgressEvent('error'), { status: 0, statusText: 'Dropped' });
    fixture.detectChanges();

    expect(comp.hasValidRoute()).toBe(false);
    expect(comp.routeRequests.lastError()?.retryable).toBe(true);

    // Even if entitlement refreshes to 0 remaining (allowed: false), Create Track stays enabled for retry!
    // Trigger entitlement lock state by simulating an entitlement refresh returning denied
    (comp as unknown as { entitlementSignal: { set(v: EntitlementResponse): void } }).entitlementSignal.set(
      MOCK_ENTITLEMENT_DENIED_RESPONSE,
    );
    fixture.detectChanges();

    const lockBanner = fixture.nativeElement.querySelector(
      '[data-testid="entitlement-lock-banner"]',
    ) as HTMLElement;
    expect(lockBanner).not.toBeNull();
    const cta = fixture.nativeElement.querySelector(
      '[data-testid="entitlement-upload-cta"]',
    ) as HTMLAnchorElement;
    expect(cta.getAttribute('href')).toContain('/my-tracks?upload=1');

    // Retry button reuses the exact same request_id and recovers replayed route!
    expect(comp.canCreateTrack()).toBe(true);
    const retryBtn = fixture.nativeElement.querySelector(
      '[data-testid="retry-route-btn"]',
    ) as HTMLButtonElement;
    retryBtn.click();

    const req2 = httpMock.expectOne('/api/routes');
    expect(req2.request.body.request_id).toBe(logicalId);
    req2.flush({ ...MOCK_ROUTE_CREATE_RESPONSE, request_id: logicalId, replayed: true });
    httpMock.expectOne('/api/me/entitlement').flush(MOCK_ENTITLEMENT_DENIED_RESPONSE);
    fixture.detectChanges();

    expect(comp.hasValidRoute()).toBe(true);
    expect(
      fixture.nativeElement.querySelector('[data-testid="route-replayed-notice"]'),
    ).not.toBeNull();
  });

  it('loads viewport edges in Rate Trails mode with west,south,east,north bbox, shows truncated hint, disambiguates nearby edges, and updates map & route colors on rating save while retaining prior state on failure (AC-74, AC-76, AC-87, AC-97)', () => {
    configure(null);
    const fixture = TestBed.createComponent(TrackMapPageComponent);
    fixture.detectChanges();
    flushInitRequests(MOCK_ENTITLEMENT_DENIED_RESPONSE, 12);
    fixture.detectChanges();

    const comp = fixture.componentInstance;

    // Seed Start & Finish + a calculated route containing network edge 42
    comp.onMapClick({ lat: 32.731, lng: 35.018 });
    comp.onMapClick({ lat: 32.685, lng: 35.062 });
    (comp as unknown as { routeSegmentsSignal: { set(v: typeof MOCK_ROUTE_CREATE_RESPONSE.segments): void } }).routeSegmentsSignal.set(
      MOCK_ROUTE_CREATE_RESPONSE.segments,
    );
    fixture.detectChanges();

    // Switch to Rate Trails mode at default zoom 13 (>= 12) -> fetches /api/network/edges with bbox=west,south,east,north
    comp.onInteractionModeChange('rate');
    fixture.detectChanges();

    const edgesReq = httpMock.expectOne((r) => r.url === '/api/network/edges');
    const bboxParts = (edgesReq.request.params.get('bbox') ?? '').split(',').map(Number);
    expect(bboxParts).toHaveLength(4);
    expect(bboxParts[0]).toBeLessThan(bboxParts[2]); // west < east
    expect(bboxParts[1]).toBeLessThan(bboxParts[3]); // south < north
    expect(edgesReq.request.params.get('zoom')).toBe('13');

    const closeEdgesResponse: NetworkEdgesViewportResponse = {
      ...MOCK_NETWORK_EDGES_VIEWPORT_RESPONSE,
      truncated: true,
      edges: [
        {
          edge_id: 42,
          avg_difficulty: 2.25,
          display_level: 2,
          report_count: 4,
          length_m: 4180.5,
          points: [
            { lat: 32.725, lng: 35.024 },
            { lat: 32.695, lng: 35.051 },
          ],
        },
        {
          edge_id: 43,
          avg_difficulty: 1.2,
          display_level: 1,
          report_count: 2,
          length_m: 3900,
          points: [
            { lat: 32.72515, lng: 35.024 },
            { lat: 32.69515, lng: 35.051 },
          ],
        },
      ],
    };
    edgesReq.flush(closeEdgesResponse);
    fixture.detectChanges();

    // AC-87: truncated === true displays zoom-in hint
    expect(
      fixture.nativeElement.querySelector('[data-testid="viewport-truncated-hint"]'),
    ).not.toBeNull();

    // AC-97: Click between closely spaced edges 42 & 43 opens Disambiguation Picker WITHOUT mutating Start/Finish
    comp.onMapClick({ lat: 32.710075, lng: 35.0375 });
    fixture.detectChanges();

    expect(comp.disambiguationOpen()).toBe(true);
    expect(comp.disambiguationCandidates()).toHaveLength(2);
    expect(comp.startPoint()).toEqual({ lat: 32.731, lng: 35.018 });
    expect(comp.finishPoint()).toEqual({ lat: 32.685, lng: 35.062 });

    // Pick edge 42 from disambiguation dialog -> opens Edge Rating dialog & fetches GET /api/network/edges/42/rating
    const pickEdge42Btn = fixture.nativeElement.querySelector(
      '[data-edge-id="42"]',
    ) as HTMLButtonElement;
    pickEdge42Btn.click();
    fixture.detectChanges();

    expect(comp.disambiguationOpen()).toBe(false);
    expect(comp.ratingDialogOpen()).toBe(true);
    httpMock.expectOne('/api/network/edges/42/rating').flush({
      ...MOCK_EDGE_RATING_RESPONSE,
      avg_difficulty: 2.25,
      display_level: 2,
      report_count: 4,
      user_rating: null,
    });
    fixture.detectChanges();

    // Choose difficulty 3 and fail save -> prior state retained (AC-76)
    const hardChoiceBtn = fixture.nativeElement.querySelector(
      '[data-difficulty="3"]',
    ) as HTMLButtonElement;
    hardChoiceBtn.click();
    fixture.detectChanges();

    const saveBtn = fixture.nativeElement.querySelector(
      '[data-testid="save-edge-rating-btn"]',
    ) as HTMLButtonElement;
    saveBtn.click();

    const failedPut = httpMock.expectOne('/api/network/edges/42/rating');
    expect(failedPut.request.method).toBe('PUT');
    failedPut.flush(
      { code: 'INTERNAL_ERROR', message: 'db error' },
      { status: 500, statusText: 'Server Error' },
    );
    fixture.detectChanges();

    expect(
      fixture.nativeElement.querySelector('[data-testid="rating-save-error"]'),
    ).not.toBeNull();
    expect(comp.viewportEdges().find((e) => e.edge_id === 42)?.display_level).toBe(2);

    // Retry save -> succeeds -> updates BOTH viewport edge and calculated route segment immediately (AC-76)
    saveBtn.click();
    const okPut = httpMock.expectOne('/api/network/edges/42/rating');
    const updatedRating: EdgeRatingResponse = {
      edge_id: 42,
      avg_difficulty: 2.8,
      display_level: 3,
      report_count: 5,
      user_rating: 3,
      graph_revision: 14,
    };
    okPut.flush(updatedRating);
    fixture.detectChanges();

    expect(comp.viewportEdges().find((e) => e.edge_id === 42)?.display_level).toBe(3);
    expect(
      comp.routeSegments().find((s) => s.source === 'network' && s.edge_id === 42)?.display_level,
    ).toBe(3);
  });

  it('preserves markers, route, and mode across runtime he <-> en language switches (AC-109)', () => {
    configure(null);
    const fixture = TestBed.createComponent(TrackMapPageComponent);
    fixture.detectChanges();
    flushInitRequests(MOCK_ENTITLEMENT_ALLOWED_RESPONSE);
    fixture.detectChanges();

    const comp = fixture.componentInstance;
    comp.onMapClick({ lat: 32.731, lng: 35.018 });
    comp.onMapClick({ lat: 32.685, lng: 35.062 });
    comp.onCreateTrack();
    httpMock.expectOne('/api/routes').flush(MOCK_ROUTE_CREATE_RESPONSE);
    httpMock.expectOne('/api/me/entitlement').flush(MOCK_ENTITLEMENT_ALLOWED_RESPONSE);
    fixture.detectChanges();

    expect(i18n.language()).toBe('he');
    expect(fixture.nativeElement.querySelector('[data-testid="track-map-page"]')?.getAttribute('dir')).toBe('rtl');

    // Flip to English at runtime
    i18n.setLanguage('en');
    fixture.detectChanges();

    expect(fixture.nativeElement.querySelector('[data-testid="track-map-page"]')?.getAttribute('dir')).toBe('ltr');
    expect(comp.startPoint()).toEqual({ lat: 32.731, lng: 35.018 });
    expect(comp.finishPoint()).toEqual({ lat: 32.685, lng: 35.062 });
    expect(comp.hasValidRoute()).toBe(true);
    expect(comp.interactionMode()).toBe('plan');

    // Flip back to Hebrew at runtime
    i18n.setLanguage('he');
    fixture.detectChanges();

    expect(fixture.nativeElement.querySelector('[data-testid="track-map-page"]')?.getAttribute('dir')).toBe('rtl');
    expect(comp.startPoint()).toEqual({ lat: 32.731, lng: 35.018 });
    expect(comp.hasValidRoute()).toBe(true);
  });

  it('resets RouteRequestService on destroy so stale errors/request_id do not leak across mounts, guards late geolocation callbacks, and re-fetches viewport edges when public config updates minZoom in rate mode', () => {
    const geoCallbacks: PositionCallback[] = [];
    const delayedGeo: GeolocationProvider = {
      getCurrentPosition: (success) => {
        geoCallbacks.push(success);
      },
    };
    configure(delayedGeo);
    const fixture1 = TestBed.createComponent(TrackMapPageComponent);
    fixture1.detectChanges();

    // Switch to rate mode while public config is still pending (default minZoom=12, zoom=13 -> 1st fetch)
    const comp1 = fixture1.componentInstance;
    comp1.onInteractionModeChange('rate');
    fixture1.detectChanges();
    httpMock.expectOne((r) => r.url === '/api/network/edges').flush(MOCK_NETWORK_EDGES_VIEWPORT_RESPONSE);

    // Public config arrives lowering/raising minZoom to 14 (> current zoom 13) -> clears viewport edges
    httpMock
      .expectOne('/api/config/public')
      .flush({ ...MOCK_PUBLIC_CONFIG_RESPONSE, network_layer_min_zoom: 14 });
    httpMock.expectOne('/api/me/entitlement').flush(MOCK_ENTITLEMENT_ALLOWED_RESPONSE);
    fixture1.detectChanges();
    expect(comp1.viewportEdges()).toEqual([]);

    // Trigger a failed retryable route calculation, then destroy the component
    comp1.onInteractionModeChange('plan');
    comp1.onMapClick({ lat: 32.731, lng: 35.018 });
    comp1.onMapClick({ lat: 32.685, lng: 35.062 });
    comp1.onCreateTrack();
    httpMock.expectOne('/api/routes').error(new ProgressEvent('error'), { status: 0 });
    fixture1.detectChanges();

    expect(comp1.routeRequests.lastError()).not.toBeNull();
    expect(comp1.routeRequests.retryableRequestId()).not.toBeNull();

    fixture1.destroy();

    // Late geolocation callback after destroy must be ignored cleanly
    expect(geoCallbacks).toHaveLength(1);
    geoCallbacks[0]({
      coords: {
        latitude: 32.1,
        longitude: 34.85,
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
    expect(comp1.mapCenter()).toEqual(ISRAEL_DEFAULT_CENTER);

    // RouteRequestService must be reset on destroy so next mount starts completely clean
    const fixture2 = TestBed.createComponent(TrackMapPageComponent);
    fixture2.detectChanges();
    flushInitRequests(MOCK_ENTITLEMENT_ALLOWED_RESPONSE);
    fixture2.detectChanges();

    expect(fixture2.componentInstance.routeRequests.lastError()).toBeNull();
    expect(fixture2.componentInstance.routeRequests.retryableRequestId()).toBeNull();
    expect(
      fixture2.nativeElement.querySelector('[data-testid="route-error-banner"]'),
    ).toBeNull();
  });
});
