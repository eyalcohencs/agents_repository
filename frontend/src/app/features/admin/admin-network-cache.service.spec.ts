import { HttpErrorResponse, HttpHeaders, HttpResponse, provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { of, throwError } from 'rxjs';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  OnTrackApiClient,
  type AdminNetworkEdgesGeoJsonResponse,
  type AdminNetworkNodesGeoJsonResponse,
  type AuthMeResponse,
} from '../../api-client';
import { AuthStateService } from '../../core';
import {
  MOCK_ADMIN_NETWORK_EDGES_GEOJSON_RESPONSE,
  MOCK_ADMIN_NETWORK_NODES_GEOJSON_RESPONSE,
  MOCK_AUTH_ME_RESPONSE,
} from '../../shared/contracts';
import {
  ADMIN_EDGE_POLYLINE_DASH_ARRAY,
  ADMIN_EDGE_POLYLINE_WEIGHT,
  AdminNetworkCacheService,
  edgesGeoJsonToPolylines,
  findNearestAdminNode,
  nodesGeoJsonToAdminNodes,
  swapGeoJsonLineString,
  swapGeoJsonPoint,
} from './admin-network-cache.service';

describe('AdminNetworkCacheService & GeoJSON helpers (AC-39, AC-40, AC-41)', () => {
  let service: AdminNetworkCacheService;
  let httpMock: HttpTestingController;
  let authState: AuthStateService;

  const ADMIN_SESSION_1: AuthMeResponse = {
    ...MOCK_AUTH_ME_RESPONSE,
    id: 1,
    username: 'SystemAdmin',
    user_type: 'system',
    session_id: 'admin-sess-1',
  };

  const ADMIN_SESSION_2: AuthMeResponse = {
    ...MOCK_AUTH_ME_RESPONSE,
    id: 2,
    username: 'SecondAdmin',
    user_type: 'system',
    session_id: 'admin-sess-2',
  };

  const REGULAR_SESSION: AuthMeResponse = {
    ...MOCK_AUTH_ME_RESPONSE,
    id: 101,
    username: 'EyalRider',
    user_type: 'regular',
    session_id: 'regular-sess-1',
  };

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    authState = TestBed.inject(AuthStateService);
    service = TestBed.inject(AdminNetworkCacheService);
    httpMock = TestBed.inject(HttpTestingController);
    service.clear();
  });

  afterEach(() => {
    httpMock.verify();
    service.clear();
  });

  it('swaps RFC 7946 GeoJSON [lng, lat] LineString and [lng, lat, ele?] Point coordinates to { lat, lng }', () => {
    const line = swapGeoJsonLineString([
      [35.024, 32.725],
      [35.051, 32.695],
    ]);
    expect(line).toEqual([
      { lat: 32.725, lng: 35.024 },
      { lat: 32.695, lng: 35.051 },
    ]);

    expect(swapGeoJsonPoint([35.024, 32.725, 295.0])).toEqual({
      lat: 32.725,
      lng: 35.024,
      ele: 295.0,
    });
    expect(swapGeoJsonPoint([35.024, 32.725], null)).toEqual({
      lat: 32.725,
      lng: 35.024,
    });
  });

  it('renders admin edges as bold dashed polylines colored by displayLevel (AC-39)', () => {
    const response: AdminNetworkEdgesGeoJsonResponse = {
      type: 'FeatureCollection',
      graph_revision: 15,
      features: [
        ...MOCK_ADMIN_NETWORK_EDGES_GEOJSON_RESPONSE.features,
        {
          type: 'Feature',
          id: 43,
          geometry: {
            type: 'LineString',
            coordinates: [
              [35.1, 32.8],
              [35.12, 32.81],
            ],
          },
          properties: {
            edge_id: 43,
            length_m: 1200,
            avg_difficulty: 1.0,
            display_level: 1,
            report_count: 0,
          },
        },
      ],
    };

    const polylines = edgesGeoJsonToPolylines(response);
    expect(polylines).toHaveLength(2);
    expect(polylines[0]).toMatchObject({
      id: 'admin-edge-42',
      source: 'network',
      displayLevel: 2,
      weight: ADMIN_EDGE_POLYLINE_WEIGHT,
      dashArray: ADMIN_EDGE_POLYLINE_DASH_ARRAY,
      points: [
        { lat: 32.725, lng: 35.024 },
        { lat: 32.695, lng: 35.051 },
      ],
    });
    expect(polylines[1].displayLevel).toBe(1);
    expect(polylines[1].color).toBeUndefined();
  });

  it('converts nodes GeoJSON into node markers and resolves zoom-scaled nearest-node hits (AC-40)', () => {
    const nodesResponse: AdminNetworkNodesGeoJsonResponse = {
      type: 'FeatureCollection',
      graph_revision: 15,
      features: [
        ...MOCK_ADMIN_NETWORK_NODES_GEOJSON_RESPONSE.features,
        {
          type: 'Feature',
          id: 11,
          geometry: {
            type: 'Point',
            coordinates: [35.2, 32.9],
          },
          properties: {
            node_id: 11,
            ele: null,
          },
        },
      ],
    };

    const nodes = nodesGeoJsonToAdminNodes(nodesResponse);
    expect(nodes).toHaveLength(2);
    expect(nodes[0].marker).toEqual({
      id: 'admin-node-10',
      kind: 'node',
      position: { lat: 32.725, lng: 35.024, ele: 295.0 },
      label: '10',
    });

    const hit = findNearestAdminNode({ lat: 32.7251, lng: 35.0241 }, nodes, 13);
    expect(hit?.nodeId).toBe(10);

    const miss = findNearestAdminNode({ lat: 31.0, lng: 34.0 }, nodes, 13);
    expect(miss).toBeNull();
  });

  it('sends If-None-Match on subsequent loads, handles 304 HttpErrorResponse cache hit, and updates on 200 invalidation (AC-41)', () => {
    let firstResult: unknown;
    service.loadAllEdges().subscribe((res) => (firstResult = res));

    const req1 = httpMock.expectOne('/api/admin/network/edges');
    expect(req1.request.headers.has('If-None-Match')).toBe(false);
    req1.flush(MOCK_ADMIN_NETWORK_EDGES_GEOJSON_RESPONSE, {
      status: 200,
      statusText: 'OK',
      headers: { ETag: '"rev-13"' },
    });

    expect(firstResult).toEqual({
      data: MOCK_ADMIN_NETWORK_EDGES_GEOJSON_RESPONSE,
      etag: '"rev-13"',
      fromCache: false,
    });
    expect(service.getEdgesEtag()).toBe('"rev-13"');

    // Second call sends If-None-Match and receives 304 HttpErrorResponse
    let secondResult: unknown;
    service.loadAllEdges().subscribe((res) => (secondResult = res));

    const req2 = httpMock.expectOne('/api/admin/network/edges');
    expect(req2.request.headers.get('If-None-Match')).toBe('"rev-13"');
    req2.flush(null, { status: 304, statusText: 'Not Modified', headers: { ETag: '"rev-13"' } });

    expect(secondResult).toEqual({
      data: MOCK_ADMIN_NETWORK_EDGES_GEOJSON_RESPONSE,
      etag: '"rev-13"',
      fromCache: true,
    });

    // Third call after graph revision bump receives 200 with updated ETag and data
    const updatedEdges: AdminNetworkEdgesGeoJsonResponse = {
      ...MOCK_ADMIN_NETWORK_EDGES_GEOJSON_RESPONSE,
      graph_revision: 14,
    };
    let thirdResult: unknown;
    service.loadAllEdges().subscribe((res) => (thirdResult = res));

    const req3 = httpMock.expectOne('/api/admin/network/edges');
    expect(req3.request.headers.get('If-None-Match')).toBe('"rev-13"');
    req3.flush(updatedEdges, {
      status: 200,
      statusText: 'OK',
      headers: { ETag: '"rev-14"' },
    });

    expect(thirdResult).toEqual({
      data: updatedEdges,
      etag: '"rev-14"',
      fromCache: false,
    });
    expect(service.getEdgesEtag()).toBe('"rev-14"');
  });

  it('handles 304 returned as an HttpResponse as well as HttpErrorResponse for nodes (AC-41)', () => {
    const api = TestBed.inject(OnTrackApiClient);
    const spy = vi.spyOn(api, 'getAdminNetworkNodes');

    spy.mockReturnValueOnce(
      of(
        new HttpResponse({
          status: 200,
          headers: new HttpHeaders({ ETag: '"nodes-13"' }),
          body: MOCK_ADMIN_NETWORK_NODES_GEOJSON_RESPONSE,
        }),
      ),
    );

    let first: unknown;
    service.loadAllNodes().subscribe((res) => (first = res));
    expect(first).toEqual({
      data: MOCK_ADMIN_NETWORK_NODES_GEOJSON_RESPONSE,
      etag: '"nodes-13"',
      fromCache: false,
    });

    // Case 1: 304 as HttpResponse
    spy.mockReturnValueOnce(
      of(
        new HttpResponse<AdminNetworkNodesGeoJsonResponse>({
          status: 304,
          headers: new HttpHeaders({ ETag: '"nodes-13"' }),
          body: null,
        }),
      ),
    );
    let second: unknown;
    service.loadAllNodes().subscribe((res) => (second = res));
    expect(second).toEqual({
      data: MOCK_ADMIN_NETWORK_NODES_GEOJSON_RESPONSE,
      etag: '"nodes-13"',
      fromCache: true,
    });

    // Case 2: 304 as HttpErrorResponse
    spy.mockReturnValueOnce(
      throwError(
        () =>
          new HttpErrorResponse({
            status: 304,
            statusText: 'Not Modified',
            headers: new HttpHeaders({ ETag: '"nodes-13"' }),
          }),
      ),
    );
    let third: unknown;
    service.loadAllNodes().subscribe((res) => (third = res));
    expect(third).toEqual({
      data: MOCK_ADMIN_NETWORK_NODES_GEOJSON_RESPONSE,
      etag: '"nodes-13"',
      fromCache: true,
    });
  });

  it('purges cached edges/nodes and ETags on logout, switch to non-admin, and switch to another admin session (AC-13, AC-41)', () => {
    authState.applyAuthMeResponse(ADMIN_SESSION_1);
    TestBed.flushEffects();

    service.loadAllEdges().subscribe();
    httpMock.expectOne('/api/admin/network/edges').flush(MOCK_ADMIN_NETWORK_EDGES_GEOJSON_RESPONSE, {
      status: 200,
      statusText: 'OK',
      headers: { ETag: '"edges-s1"' },
    });
    service.loadAllNodes().subscribe();
    httpMock.expectOne('/api/admin/network/nodes').flush(MOCK_ADMIN_NETWORK_NODES_GEOJSON_RESPONSE, {
      status: 200,
      statusText: 'OK',
      headers: { ETag: '"nodes-s1"' },
    });

    expect(service.getEdgesEtag()).toBe('"edges-s1"');
    expect(service.getNodesEtag()).toBe('"nodes-s1"');

    // Logout clears cache immediately via effect & scope reconciliation
    authState.clearLocalSession();
    TestBed.flushEffects();
    expect(service.getEdgesEtag()).toBeNull();
    expect(service.getNodesEtag()).toBeNull();

    // Re-login as Admin 1 and repopulate cache
    authState.applyAuthMeResponse(ADMIN_SESSION_1);
    TestBed.flushEffects();
    service.loadAllEdges().subscribe();
    const reLoginReq = httpMock.expectOne('/api/admin/network/edges');
    expect(reLoginReq.request.headers.has('If-None-Match')).toBe(false);
    reLoginReq.flush(MOCK_ADMIN_NETWORK_EDGES_GEOJSON_RESPONSE, {
      status: 200,
      statusText: 'OK',
      headers: { ETag: '"edges-s1-b"' },
    });
    expect(service.getEdgesEtag()).toBe('"edges-s1-b"');

    // Switch to regular (non-admin) user purges cache and never sends stale ETag
    authState.applyAuthMeResponse(REGULAR_SESSION);
    TestBed.flushEffects();
    expect(service.getEdgesEtag()).toBeNull();
    service.loadAllEdges().subscribe({ error: () => undefined });
    const regularReq = httpMock.expectOne('/api/admin/network/edges');
    expect(regularReq.request.headers.has('If-None-Match')).toBe(false);
    regularReq.flush({ code: 'FORBIDDEN', message: 'Forbidden' }, { status: 403, statusText: 'Forbidden' });

    // Switch from Admin 1 to Admin 2 also purges cache across admin sessions
    authState.applyAuthMeResponse(ADMIN_SESSION_1);
    TestBed.flushEffects();
    service.loadAllNodes().subscribe();
    httpMock.expectOne('/api/admin/network/nodes').flush(MOCK_ADMIN_NETWORK_NODES_GEOJSON_RESPONSE, {
      status: 200,
      statusText: 'OK',
      headers: { ETag: '"nodes-s1"' },
    });
    expect(service.getNodesEtag()).toBe('"nodes-s1"');

    authState.applyAuthMeResponse(ADMIN_SESSION_2);
    TestBed.flushEffects();
    expect(service.getNodesEtag()).toBeNull();
  });

  it('purges cached edges and nodes on 401 and 403 responses and avoids caching in-flight responses after logout (AC-13, AC-41)', () => {
    authState.applyAuthMeResponse(ADMIN_SESSION_1);
    TestBed.flushEffects();

    // Populate edges & nodes cache
    service.loadAllEdges().subscribe();
    httpMock.expectOne('/api/admin/network/edges').flush(MOCK_ADMIN_NETWORK_EDGES_GEOJSON_RESPONSE, {
      status: 200,
      statusText: 'OK',
      headers: { ETag: '"edges-13"' },
    });
    service.loadAllNodes().subscribe();
    httpMock.expectOne('/api/admin/network/nodes').flush(MOCK_ADMIN_NETWORK_NODES_GEOJSON_RESPONSE, {
      status: 200,
      statusText: 'OK',
      headers: { ETag: '"nodes-13"' },
    });

    // 401 on edges purges both caches
    let status401: number | null = null;
    service.loadAllEdges().subscribe({
      error: (err: HttpErrorResponse) => {
        status401 = err.status;
      },
    });
    httpMock
      .expectOne('/api/admin/network/edges')
      .flush({ code: 'UNAUTHORIZED', message: 'Session expired' }, { status: 401, statusText: 'Unauthorized' });

    expect(status401).toBe(401);
    expect(service.getEdgesEtag()).toBeNull();
    expect(service.getNodesEtag()).toBeNull();

    // Repopulate nodes, then 403 purges cache
    service.loadAllNodes().subscribe();
    httpMock.expectOne('/api/admin/network/nodes').flush(MOCK_ADMIN_NETWORK_NODES_GEOJSON_RESPONSE, {
      status: 200,
      statusText: 'OK',
      headers: { ETag: '"nodes-14"' },
    });
    expect(service.getNodesEtag()).toBe('"nodes-14"');

    let status403: number | null = null;
    service.loadAllNodes().subscribe({
      error: (err: HttpErrorResponse) => {
        status403 = err.status;
      },
    });
    httpMock
      .expectOne('/api/admin/network/nodes')
      .flush({ code: 'FORBIDDEN', message: 'Forbidden' }, { status: 403, statusText: 'Forbidden' });
    expect(status403).toBe(403);
    expect(service.getNodesEtag()).toBeNull();

    // In-flight request completing after logout must NOT repopulate cache
    service.loadAllEdges().subscribe();
    const inFlightReq = httpMock.expectOne('/api/admin/network/edges');
    authState.clearLocalSession();
    TestBed.flushEffects();
    inFlightReq.flush(MOCK_ADMIN_NETWORK_EDGES_GEOJSON_RESPONSE, {
      status: 200,
      statusText: 'OK',
      headers: { ETag: '"stale-in-flight"' },
    });
    expect(service.getEdgesEtag()).toBeNull();
  });
});
