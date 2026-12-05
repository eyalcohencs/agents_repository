import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { LoadingOverlayService } from '../../core';
import {
  MOCK_ADMIN_NETWORK_EDGES_GEOJSON_RESPONSE,
  MOCK_ADMIN_NETWORK_NODES_GEOJSON_RESPONSE,
} from '../../shared/contracts';
import {
  ADMIN_EDGE_POLYLINE_DASH_ARRAY,
  ADMIN_EDGE_POLYLINE_WEIGHT,
  AdminNetworkCacheService,
} from './admin-network-cache.service';
import { AdminRepositoryMapPageComponent } from './admin-repository-map-page.component';

describe('AdminRepositoryMapPageComponent (AC-39, AC-40, AC-41, AC-49)', () => {
  let httpMock: HttpTestingController;
  let loadingOverlay: LoadingOverlayService;
  let cache: AdminNetworkCacheService;

  beforeEach(() => {
    localStorage.clear();
    TestBed.configureTestingModule({
      imports: [AdminRepositoryMapPageComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    httpMock = TestBed.inject(HttpTestingController);
    loadingOverlay = TestBed.inject(LoadingOverlayService);
    cache = TestBed.inject(AdminNetworkCacheService);
    cache.clear();
  });

  afterEach(() => {
    httpMock.verify();
    loadingOverlay.reset();
    cache.clear();
  });

  it('tracks global loading overlay during Load all tracks, swaps [lng,lat] to {lat,lng}, renders bold dashed polylines, and reuses 304 cache (AC-39, AC-41, AC-49)', () => {
    const fixture = TestBed.createComponent(AdminRepositoryMapPageComponent);
    fixture.detectChanges();
    const cmp = fixture.componentInstance;
    const el = fixture.nativeElement as HTMLElement;

    expect(loadingOverlay.active()).toBe(false);

    const tracksBtn = el.querySelector<HTMLButtonElement>('[data-testid="load-all-tracks-btn"]');
    tracksBtn?.click();
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(true);
    expect(cmp.loadingEdges()).toBe(true);

    const req1 = httpMock.expectOne('/api/admin/network/edges');
    req1.flush(MOCK_ADMIN_NETWORK_EDGES_GEOJSON_RESPONSE, {
      status: 200,
      statusText: 'OK',
      headers: { ETag: '"edges-13"' },
    });
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(false);
    expect(cmp.edgePolylines()).toHaveLength(1);
    expect(cmp.edgePolylines()[0]).toMatchObject({
      source: 'network',
      displayLevel: 2,
      weight: ADMIN_EDGE_POLYLINE_WEIGHT,
      dashArray: ADMIN_EDGE_POLYLINE_DASH_ARRAY,
      points: [
        { lat: 32.725, lng: 35.024 },
        { lat: 32.695, lng: 35.051 },
      ],
    });
    expect(cmp.edgesStatus()).toEqual({ count: 1, revision: 13, fromCache: false });

    // Second click revalidates via If-None-Match and handles 304 cache hit
    tracksBtn?.click();
    fixture.detectChanges();
    expect(loadingOverlay.active()).toBe(true);

    const req2 = httpMock.expectOne('/api/admin/network/edges');
    expect(req2.request.headers.get('If-None-Match')).toBe('"edges-13"');
    req2.flush(null, { status: 304, statusText: 'Not Modified', headers: { ETag: '"edges-13"' } });
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(false);
    expect(cmp.edgePolylines()).toHaveLength(1);
    expect(cmp.edgesStatus()?.fromCache).toBe(true);
  });

  it('tracks global loading overlay during Load all points, renders node markers, and opens/closes coordinate popup on node click (AC-40, AC-49)', () => {
    const fixture = TestBed.createComponent(AdminRepositoryMapPageComponent);
    fixture.detectChanges();
    const cmp = fixture.componentInstance;
    const el = fixture.nativeElement as HTMLElement;

    const pointsBtn = el.querySelector<HTMLButtonElement>('[data-testid="load-all-points-btn"]');
    pointsBtn?.click();
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(true);
    const req = httpMock.expectOne('/api/admin/network/nodes');
    req.flush(MOCK_ADMIN_NETWORK_NODES_GEOJSON_RESPONSE, {
      status: 200,
      statusText: 'OK',
      headers: { ETag: '"nodes-13"' },
    });
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(false);
    expect(cmp.nodeMarkers()).toHaveLength(1);
    expect(cmp.nodeMarkers()[0]).toEqual({
      id: 'admin-node-10',
      kind: 'node',
      position: { lat: 32.725, lng: 35.024, ele: 295.0 },
      label: '10',
    });

    // Click near node #10 opens coordinate popup
    cmp.onMapClick({ lat: 32.725, lng: 35.024 });
    fixture.detectChanges();

    const popup = el.querySelector('[data-testid="node-coordinate-popup"]');
    expect(popup).not.toBeNull();
    expect(el.querySelector('[data-testid="node-popup-lat"]')?.textContent).toContain('32.725000');
    expect(el.querySelector('[data-testid="node-popup-lng"]')?.textContent).toContain('35.024000');
    expect(el.querySelector('[data-testid="node-popup-ele"]')?.textContent).toContain('295');

    // Close popup via close button
    el.querySelector<HTMLButtonElement>('[data-testid="close-node-popup-btn"]')?.click();
    fixture.detectChanges();
    expect(el.querySelector('[data-testid="node-coordinate-popup"]')).toBeNull();
  });

  it('releases global loading overlay, purges cache, and clears previously rendered map layers on 401/403 (AC-13, AC-41, AC-49)', () => {
    const fixture = TestBed.createComponent(AdminRepositoryMapPageComponent);
    fixture.detectChanges();
    const cmp = fixture.componentInstance;

    // First load both tracks & points and open a node popup
    cmp.loadAllTracks();
    httpMock.expectOne('/api/admin/network/edges').flush(MOCK_ADMIN_NETWORK_EDGES_GEOJSON_RESPONSE, {
      status: 200,
      statusText: 'OK',
      headers: { ETag: '"edges-13"' },
    });
    cmp.loadAllPoints();
    httpMock.expectOne('/api/admin/network/nodes').flush(MOCK_ADMIN_NETWORK_NODES_GEOJSON_RESPONSE, {
      status: 200,
      statusText: 'OK',
      headers: { ETag: '"nodes-13"' },
    });
    cmp.onMapClick({ lat: 32.725, lng: 35.024 });
    fixture.detectChanges();

    expect(cmp.edgePolylines()).toHaveLength(1);
    expect(cmp.loadedNodes()).toHaveLength(1);
    expect(cmp.selectedNode()).not.toBeNull();
    expect(cmp.edgesStatus()).not.toBeNull();
    expect(cmp.nodesStatus()).not.toBeNull();

    // Subsequent 403 clears all rendered layers, popup, status chips, and cache ETags
    cmp.loadAllTracks();
    expect(loadingOverlay.active()).toBe(true);

    httpMock
      .expectOne('/api/admin/network/edges')
      .flush({ code: 'FORBIDDEN', message: 'Forbidden' }, { status: 403, statusText: 'Forbidden' });
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(false);
    expect(cmp.error()?.code).toBe('FORBIDDEN');
    expect(cmp.edgePolylines()).toHaveLength(0);
    expect(cmp.loadedNodes()).toHaveLength(0);
    expect(cmp.selectedNode()).toBeNull();
    expect(cmp.edgesStatus()).toBeNull();
    expect(cmp.nodesStatus()).toBeNull();
    expect(cache.getEdgesEtag()).toBeNull();
    expect(cache.getNodesEtag()).toBeNull();
    expect(
      (fixture.nativeElement as HTMLElement).querySelector('[data-testid="admin-map-error"]'),
    ).not.toBeNull();

    // Also verify 401 on loadAllPoints clears layers & cache
    cmp.loadAllPoints();
    httpMock.expectOne('/api/admin/network/nodes').flush(MOCK_ADMIN_NETWORK_NODES_GEOJSON_RESPONSE, {
      status: 200,
      statusText: 'OK',
      headers: { ETag: '"nodes-14"' },
    });
    expect(cmp.loadedNodes()).toHaveLength(1);

    cmp.loadAllPoints();
    httpMock
      .expectOne('/api/admin/network/nodes')
      .flush({ code: 'UNAUTHORIZED', message: 'Session expired' }, { status: 401, statusText: 'Unauthorized' });
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(false);
    expect(cmp.loadedNodes()).toHaveLength(0);
    expect(cmp.nodesStatus()).toBeNull();
    expect(cache.getNodesEtag()).toBeNull();
  });
});
