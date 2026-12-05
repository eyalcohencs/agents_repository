import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import type { RouteCreateResponse } from '../../api-client';
import { LoadingOverlayService } from '../../core';
import { MOCK_ROUTE_CREATE_RESPONSE } from '../../shared/contracts';
import { AdminPlaygroundPageComponent } from './admin-playground-page.component';

const MOCK_PLAYGROUND_RESPONSE: RouteCreateResponse = {
  ...MOCK_ROUTE_CREATE_RESPONSE,
  replayed: false,
  diagnostics: {
    branch: 'connected',
    algorithm: 'pgr_bdDijkstra',
    cost_mode: 'distance',
    entry_node_id: 10,
    exit_node_id: 24,
    entry_distance_m: 145.4,
    exit_distance_m: 82.0,
    graph_revision: 13,
    internal_query_ms: 14.2,
    external_latency_ms: 118.5,
  },
};

describe('AdminPlaygroundPageComponent (AC-38, AC-49)', () => {
  let httpMock: HttpTestingController;
  let loadingOverlay: LoadingOverlayService;

  beforeEach(() => {
    localStorage.clear();
    TestBed.configureTestingModule({
      imports: [AdminPlaygroundPageComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    httpMock = TestBed.inject(HttpTestingController);
    loadingOverlay = TestBed.inject(LoadingOverlayService);
  });

  afterEach(() => {
    httpMock.verify();
    loadingOverlay.reset();
  });

  it('honors admin entitlement exemption (never calls /api/me/entitlement), supports 3-click Start/Finish + Clear All, sends include_diagnostics: true with UUID request_id, tracks global spinner, and renders diagnostics panel (AC-38, AC-49)', () => {
    const fixture = TestBed.createComponent(AdminPlaygroundPageComponent);
    fixture.detectChanges();
    const cmp = fixture.componentInstance;
    const el = fixture.nativeElement as HTMLElement;

    // Never queries entitlement endpoint
    httpMock.expectNone('/api/me/entitlement');
    expect(el.querySelector('[data-testid="admin-exempt-badge"]')).not.toBeNull();
    expect(cmp.canSubmit()).toBe(false);

    // 1st click -> Start
    cmp.onMapClick({ lat: 32.731, lng: 35.018 });
    // 2nd click -> Finish
    cmp.onMapClick({ lat: 32.685, lng: 35.062 });
    fixture.detectChanges();

    expect(cmp.markers()).toHaveLength(2);
    expect(cmp.markers().map((m) => m.kind)).toEqual(['start', 'finish']);
    expect(cmp.canSubmit()).toBe(true);

    // Submit Create Track
    cmp.createRoute();
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(true);

    const req = httpMock.expectOne('/api/routes');
    expect(req.request.method).toBe('POST');
    expect(req.request.body).toMatchObject({
      start_lat: 32.731,
      start_lng: 35.018,
      end_lat: 32.685,
      end_lng: 35.062,
      include_diagnostics: true,
    });
    expect(req.request.body.request_id).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i,
    );

    req.flush(MOCK_PLAYGROUND_RESPONSE);
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(false);
    expect(cmp.routePolylines()).toHaveLength(3);
    expect(cmp.routePolylines().map((p) => p.source)).toEqual(['external', 'network', 'external']);
    expect(cmp.routePolylines()[1].displayLevel).toBe(2);

    // Diagnostics panel renders all RouteDiagnosticsSchema fields
    expect(el.querySelector('[data-testid="playground-diagnostics-panel"]')).not.toBeNull();
    expect(el.querySelector('[data-testid="diag-algorithm"]')?.textContent).toContain(
      'pgr_bdDijkstra',
    );
    expect(el.querySelector('[data-testid="diag-entry-node-id"]')?.textContent).toContain('10');
    expect(el.querySelector('[data-testid="diag-exit-node-id"]')?.textContent).toContain('24');
    expect(el.querySelector('[data-testid="diag-entry-distance-m"]')?.textContent).toContain(
      '145.4',
    );
    expect(el.querySelector('[data-testid="diag-exit-distance-m"]')?.textContent).toContain('82');
    expect(el.querySelector('[data-testid="diag-graph-revision"]')?.textContent).toContain('13');
    expect(el.querySelector('[data-testid="diag-internal-query-ms"]')?.textContent).toContain(
      '14.2',
    );
    expect(el.querySelector('[data-testid="diag-external-latency-ms"]')?.textContent).toContain(
      '118.5',
    );

    // 3rd click resets Start to new point and clears Finish & previous route/diagnostics
    cmp.onMapClick({ lat: 32.8, lng: 35.1 });
    fixture.detectChanges();
    expect(cmp.startPoint()).toEqual({ lat: 32.8, lng: 35.1 });
    expect(cmp.endPoint()).toBeNull();
    expect(cmp.routeResponse()).toBeNull();
    expect(el.querySelector('[data-testid="playground-diagnostics-panel"]')).toBeNull();

    // Clear All clears everything
    cmp.clearAll();
    fixture.detectChanges();
    expect(cmp.startPoint()).toBeNull();
    expect(cmp.endPoint()).toBeNull();
    expect(cmp.markers()).toHaveLength(0);
  });

  it('supports manual numeric coordinate inputs and releases spinner on API error (AC-38, AC-49)', () => {
    const fixture = TestBed.createComponent(AdminPlaygroundPageComponent);
    fixture.detectChanges();
    const cmp = fixture.componentInstance;

    cmp.coordForm.setValue({
      startLat: '32.731',
      startLng: '35.018',
      endLat: '32.685',
      endLng: '35.062',
    });
    cmp.syncPointsFromInputs();
    fixture.detectChanges();

    expect(cmp.canSubmit()).toBe(true);
    cmp.createRoute();
    expect(loadingOverlay.active()).toBe(true);

    httpMock
      .expectOne('/api/routes')
      .flush(
        { code: 'ROUTING_PROVIDER_ERROR', message: 'External router failed' },
        { status: 502, statusText: 'Bad Gateway' },
      );
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(false);
    expect(cmp.error()?.code).toBe('ROUTING_PROVIDER_ERROR');
    expect(
      (fixture.nativeElement as HTMLElement).querySelector('[data-testid="playground-api-error"]'),
    ).not.toBeNull();
  });
});
