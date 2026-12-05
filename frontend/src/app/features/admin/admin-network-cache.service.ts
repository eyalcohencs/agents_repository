import { HttpErrorResponse, HttpResponse } from '@angular/common/http';
import { Injectable, effect, inject } from '@angular/core';
import { Observable, catchError, map, of, throwError } from 'rxjs';
import {
  OnTrackApiClient,
  type AdminNetworkEdgesGeoJsonResponse,
  type AdminNetworkNodesGeoJsonResponse,
  type CoordinateSchema,
  type DifficultyLevel,
} from '../../api-client';
import { AuthStateService } from '../../core';
import { difficultyToDisplayLevel } from '../../shared/contracts';
import type { OtMapBounds, OtMapMarker, OtMapPolyline } from '../../shared/map';

export const ADMIN_EDGE_POLYLINE_WEIGHT = 6;
export const ADMIN_EDGE_POLYLINE_DASH_ARRAY = '10 6';
export const DEFAULT_NODE_HIT_TOLERANCE_PX = 22;

export interface CachedGeoJsonResult<T> {
  readonly data: T;
  readonly etag: string | null;
  readonly fromCache: boolean;
}

interface CacheEntry<T> {
  readonly etag: string | null;
  readonly data: T;
  readonly scopeKey: string;
}

export interface AdminMapNode {
  readonly nodeId: number;
  readonly lat: number;
  readonly lng: number;
  readonly ele: number | null;
  readonly marker: OtMapMarker;
}

function isFiniteLatLng(lat: unknown, lng: unknown): boolean {
  return (
    typeof lat === 'number' &&
    typeof lng === 'number' &&
    Number.isFinite(lat) &&
    Number.isFinite(lng) &&
    lat >= -90 &&
    lat <= 90 &&
    lng >= -180 &&
    lng <= 180
  );
}

/**
 * Converts RFC 7946 GeoJSON LineString coordinates `[lng, lat]` to `{ lat, lng }`.
 */
export function swapGeoJsonLineString(
  coordinates: readonly [number, number][],
): CoordinateSchema[] {
  const points: CoordinateSchema[] = [];
  for (const coord of coordinates) {
    if (!Array.isArray(coord) || coord.length < 2) {
      continue;
    }
    const lng = coord[0];
    const lat = coord[1];
    if (!isFiniteLatLng(lat, lng)) {
      continue;
    }
    points.push({ lat, lng });
  }
  return points;
}

/**
 * Converts RFC 7946 GeoJSON Point coordinates `[lng, lat, ele?]` to `{ lat, lng, ele? }`.
 */
export function swapGeoJsonPoint(
  coordinate: readonly [number, number] | readonly [number, number, number],
  propertyElevation?: number | null,
): CoordinateSchema | null {
  if (!Array.isArray(coordinate) || coordinate.length < 2) {
    return null;
  }
  const lng = coordinate[0];
  const lat = coordinate[1];
  if (!isFiniteLatLng(lat, lng)) {
    return null;
  }
  const rawEle =
    typeof propertyElevation === 'number' && Number.isFinite(propertyElevation)
      ? propertyElevation
      : coordinate.length >= 3 && typeof coordinate[2] === 'number' && Number.isFinite(coordinate[2])
        ? coordinate[2]
        : null;

  return rawEle !== null ? { lat, lng, ele: rawEle } : { lat, lng };
}

function resolveEdgeDisplayLevel(
  displayLevel: DifficultyLevel | null | undefined,
  avgDifficulty: number | null | undefined,
): DifficultyLevel {
  if (displayLevel === 1 || displayLevel === 2 || displayLevel === 3) {
    return displayLevel;
  }
  if (
    typeof avgDifficulty === 'number' &&
    Number.isFinite(avgDifficulty) &&
    avgDifficulty >= 1 &&
    avgDifficulty <= 3
  ) {
    return difficultyToDisplayLevel(avgDifficulty);
  }
  return 1;
}

/**
 * Converts admin edges GeoJSON FeatureCollection to bold dashed `OtMapPolyline` objects
 * colored strictly by difficulty `displayLevel` (AC-39).
 */
export function edgesGeoJsonToPolylines(
  response: AdminNetworkEdgesGeoJsonResponse,
): OtMapPolyline[] {
  const polylines: OtMapPolyline[] = [];
  for (const feature of response.features) {
    const points = swapGeoJsonLineString(feature.geometry.coordinates);
    if (points.length < 2) {
      continue;
    }
    const edgeId = feature.properties.edge_id ?? feature.id;
    polylines.push({
      id: `admin-edge-${edgeId}`,
      points,
      source: 'network',
      displayLevel: resolveEdgeDisplayLevel(
        feature.properties.display_level,
        feature.properties.avg_difficulty,
      ),
      weight: ADMIN_EDGE_POLYLINE_WEIGHT,
      dashArray: ADMIN_EDGE_POLYLINE_DASH_ARRAY,
      opacity: 0.95,
    });
  }
  return polylines;
}

/**
 * Converts admin nodes GeoJSON FeatureCollection to `AdminMapNode` records with `kind: 'node'` markers (AC-40).
 */
export function nodesGeoJsonToAdminNodes(
  response: AdminNetworkNodesGeoJsonResponse,
): AdminMapNode[] {
  const nodes: AdminMapNode[] = [];
  for (const feature of response.features) {
    const coord = swapGeoJsonPoint(feature.geometry.coordinates, feature.properties.ele);
    if (!coord) {
      continue;
    }
    const nodeId = feature.properties.node_id ?? feature.id;
    const ele = typeof coord.ele === 'number' && Number.isFinite(coord.ele) ? coord.ele : null;
    nodes.push({
      nodeId,
      lat: coord.lat,
      lng: coord.lng,
      ele,
      marker: {
        id: `admin-node-${nodeId}`,
        position: coord,
        kind: 'node',
        label: String(nodeId),
      },
    });
  }
  return nodes;
}

function projectToWorldPixels(point: CoordinateSchema, zoom: number): { x: number; y: number } {
  const worldSize = 256 * Math.pow(2, zoom);
  const x = ((point.lng + 180) / 360) * worldSize;
  const sinLat = Math.min(Math.max(Math.sin((point.lat * Math.PI) / 180), -0.9999), 0.9999);
  const y = (0.5 - Math.log((1 + sinLat) / (1 - sinLat)) / (4 * Math.PI)) * worldSize;
  return { x, y };
}

/**
 * Finds the nearest loaded admin node within `tolerancePx` (in Web Mercator CSS pixels at `zoom`).
 */
export function findNearestAdminNode(
  clickPos: CoordinateSchema,
  nodes: readonly AdminMapNode[],
  zoom: number,
  tolerancePx: number = DEFAULT_NODE_HIT_TOLERANCE_PX,
): AdminMapNode | null {
  if (nodes.length === 0 || !isFiniteLatLng(clickPos.lat, clickPos.lng)) {
    return null;
  }
  const clickPx = projectToWorldPixels(clickPos, zoom);
  let bestNode: AdminMapNode | null = null;
  let bestDist = Number.POSITIVE_INFINITY;

  for (const node of nodes) {
    const nodePx = projectToWorldPixels({ lat: node.lat, lng: node.lng }, zoom);
    const dist = Math.hypot(clickPx.x - nodePx.x, clickPx.y - nodePx.y);
    if (dist <= tolerancePx && (dist < bestDist || (dist === bestDist && bestNode && node.nodeId < bestNode.nodeId))) {
      bestDist = dist;
      bestNode = node;
    }
  }
  return bestNode;
}

export function computeBoundsForCoordinates(
  points: readonly CoordinateSchema[],
): OtMapBounds | null {
  if (points.length === 0) {
    return null;
  }
  let south = Number.POSITIVE_INFINITY;
  let north = Number.NEGATIVE_INFINITY;
  let west = Number.POSITIVE_INFINITY;
  let east = Number.NEGATIVE_INFINITY;

  for (const pt of points) {
    if (!isFiniteLatLng(pt.lat, pt.lng)) {
      continue;
    }
    if (pt.lat < south) south = pt.lat;
    if (pt.lat > north) north = pt.lat;
    if (pt.lng < west) west = pt.lng;
    if (pt.lng > east) east = pt.lng;
  }

  if (!Number.isFinite(south) || !Number.isFinite(north) || !Number.isFinite(west) || !Number.isFinite(east)) {
    return null;
  }

  return { south, west, north, east };
}

function readEtagHeader(headers: { get(name: string): string | null } | null | undefined): string | null {
  if (!headers) {
    return null;
  }
  const raw = headers.get('ETag') ?? headers.get('etag');
  const trimmed = raw?.trim() ?? '';
  return trimmed.length > 0 ? trimmed : null;
}

/**
 * ETag / 304 revalidation cache for admin repository network edges & nodes (AC-13, AC-41).
 * Bound to the active `AuthStateService` session/user/role lifecycle and purged immediately
 * on logout, user/session switch, loss of admin role, or `401`/`403` responses.
 */
@Injectable({ providedIn: 'root' })
export class AdminNetworkCacheService {
  private readonly api = inject(OnTrackApiClient);
  private readonly authState = inject(AuthStateService);

  private edgesCache: CacheEntry<AdminNetworkEdgesGeoJsonResponse> | null = null;
  private nodesCache: CacheEntry<AdminNetworkNodesGeoJsonResponse> | null = null;
  private lastAuthScopeKey = this.computeAuthScopeKey();

  constructor() {
    effect(() => {
      const nextScopeKey = this.computeAuthScopeKey();
      const nonAdminAuthenticated = this.isNonAdminAuthenticated();
      if (nextScopeKey !== this.lastAuthScopeKey || nonAdminAuthenticated) {
        this.clear();
        this.lastAuthScopeKey = nextScopeKey;
      }
    });
  }

  getEdgesEtag(): string | null {
    this.reconcileAuthScope();
    return this.edgesCache?.etag ?? null;
  }

  getNodesEtag(): string | null {
    this.reconcileAuthScope();
    return this.nodesCache?.etag ?? null;
  }

  clear(): void {
    this.edgesCache = null;
    this.nodesCache = null;
  }

  loadAllEdges(): Observable<CachedGeoJsonResult<AdminNetworkEdgesGeoJsonResponse>> {
    this.reconcileAuthScope();
    const requestScopeKey = this.computeAuthScopeKey();
    const canUseCache = !this.isNonAdminAuthenticated();
    const cached =
      canUseCache && this.edgesCache && this.edgesCache.scopeKey === requestScopeKey
        ? this.edgesCache
        : null;

    return this.api
      .getAdminNetworkEdges({
        ifNoneMatch: cached?.etag ?? undefined,
        observe: 'response',
      })
      .pipe(
        map((response: HttpResponse<AdminNetworkEdgesGeoJsonResponse>) => {
          const scopeMatches =
            this.computeAuthScopeKey() === requestScopeKey && !this.isNonAdminAuthenticated();

          if (response.status === 304 && cached && scopeMatches) {
            const nextEtag = readEtagHeader(response.headers) ?? cached.etag;
            this.edgesCache = { etag: nextEtag, data: cached.data, scopeKey: requestScopeKey };
            return { data: cached.data, etag: nextEtag, fromCache: true };
          }
          const body = response.body;
          if (!body) {
            throw new Error('Empty admin network edges response');
          }
          const etag = readEtagHeader(response.headers);
          if (scopeMatches) {
            this.edgesCache = { etag, data: body, scopeKey: requestScopeKey };
          } else {
            this.clear();
          }
          return { data: body, etag, fromCache: false };
        }),
        catchError((err: unknown) => {
          if (err instanceof HttpErrorResponse && (err.status === 401 || err.status === 403)) {
            this.clear();
            return throwError(() => err);
          }
          const scopeMatches =
            this.computeAuthScopeKey() === requestScopeKey && !this.isNonAdminAuthenticated();
          if (err instanceof HttpErrorResponse && err.status === 304 && cached && scopeMatches) {
            const nextEtag = readEtagHeader(err.headers) ?? cached.etag;
            this.edgesCache = { etag: nextEtag, data: cached.data, scopeKey: requestScopeKey };
            return of({ data: cached.data, etag: nextEtag, fromCache: true });
          }
          return throwError(() => err);
        }),
      );
  }

  loadAllNodes(): Observable<CachedGeoJsonResult<AdminNetworkNodesGeoJsonResponse>> {
    this.reconcileAuthScope();
    const requestScopeKey = this.computeAuthScopeKey();
    const canUseCache = !this.isNonAdminAuthenticated();
    const cached =
      canUseCache && this.nodesCache && this.nodesCache.scopeKey === requestScopeKey
        ? this.nodesCache
        : null;

    return this.api
      .getAdminNetworkNodes({
        ifNoneMatch: cached?.etag ?? undefined,
        observe: 'response',
      })
      .pipe(
        map((response: HttpResponse<AdminNetworkNodesGeoJsonResponse>) => {
          const scopeMatches =
            this.computeAuthScopeKey() === requestScopeKey && !this.isNonAdminAuthenticated();

          if (response.status === 304 && cached && scopeMatches) {
            const nextEtag = readEtagHeader(response.headers) ?? cached.etag;
            this.nodesCache = { etag: nextEtag, data: cached.data, scopeKey: requestScopeKey };
            return { data: cached.data, etag: nextEtag, fromCache: true };
          }
          const body = response.body;
          if (!body) {
            throw new Error('Empty admin network nodes response');
          }
          const etag = readEtagHeader(response.headers);
          if (scopeMatches) {
            this.nodesCache = { etag, data: body, scopeKey: requestScopeKey };
          } else {
            this.clear();
          }
          return { data: body, etag, fromCache: false };
        }),
        catchError((err: unknown) => {
          if (err instanceof HttpErrorResponse && (err.status === 401 || err.status === 403)) {
            this.clear();
            return throwError(() => err);
          }
          const scopeMatches =
            this.computeAuthScopeKey() === requestScopeKey && !this.isNonAdminAuthenticated();
          if (err instanceof HttpErrorResponse && err.status === 304 && cached && scopeMatches) {
            const nextEtag = readEtagHeader(err.headers) ?? cached.etag;
            this.nodesCache = { etag: nextEtag, data: cached.data, scopeKey: requestScopeKey };
            return of({ data: cached.data, etag: nextEtag, fromCache: true });
          }
          return throwError(() => err);
        }),
      );
  }

  private computeAuthScopeKey(): string {
    const sessionId = this.authState.sessionId() ?? 'none';
    const userId = this.authState.user()?.id ?? 'none';
    const isAdmin = this.authState.isAdmin() ? '1' : '0';
    return `${sessionId}:${userId}:${isAdmin}`;
  }

  private isNonAdminAuthenticated(): boolean {
    return this.authState.user() !== null && !this.authState.isAdmin();
  }

  private reconcileAuthScope(): void {
    const currentKey = this.computeAuthScopeKey();
    if (currentKey !== this.lastAuthScopeKey || this.isNonAdminAuthenticated()) {
      this.clear();
      this.lastAuthScopeKey = currentKey;
    }
  }
}
