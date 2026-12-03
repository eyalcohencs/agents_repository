import type {
  CoordinateSchema,
  DifficultyLevel,
  NetworkEdgeSchema,
  RouteSegmentSchema,
} from '../../api-client';
import { difficultyToDisplayLevel } from '../../shared/contracts';

export const DEFAULT_EDGE_HIT_TOLERANCE_PX = 20;

export interface RatableEdgeCandidate {
  readonly edgeId: number;
  readonly points: readonly CoordinateSchema[];
  readonly avgDifficulty: number;
  readonly displayLevel: DifficultyLevel;
  readonly reportCount: number;
  readonly lengthM: number | null;
  readonly onActiveRoute: boolean;
}

export interface NearbyEdgeMatch {
  readonly edge: RatableEdgeCandidate;
  readonly distancePx: number;
}

export type EdgeSelectionResolution =
  | { readonly kind: 'none' }
  | { readonly kind: 'single'; readonly edge: RatableEdgeCandidate }
  | { readonly kind: 'ambiguous'; readonly candidates: readonly NearbyEdgeMatch[] };

interface PixelPoint {
  readonly x: number;
  readonly y: number;
}

/**
 * Projects a WGS84 lat/lng coordinate to Web Mercator CSS pixel coordinates at `zoom`.
 * Works identically across Leaflet and HeadlessCanvasMapAdapter.
 */
export function projectLatLngToWorldPixels(point: CoordinateSchema, zoom: number): PixelPoint {
  const worldSize = 256 * Math.pow(2, zoom);
  const x = ((point.lng + 180) / 360) * worldSize;
  const sinLat = Math.min(Math.max(Math.sin((point.lat * Math.PI) / 180), -0.9999), 0.9999);
  const y = (0.5 - Math.log((1 + sinLat) / (1 - sinLat)) / (4 * Math.PI)) * worldSize;
  return { x, y };
}

function pointToSegmentDistancePx(p: PixelPoint, a: PixelPoint, b: PixelPoint): number {
  const dx = b.x - a.x;
  const dy = b.y - a.y;
  const lenSq = dx * dx + dy * dy;
  if (lenSq === 0) {
    return Math.hypot(p.x - a.x, p.y - a.y);
  }
  const t = Math.min(Math.max(((p.x - a.x) * dx + (p.y - a.y) * dy) / lenSq, 0), 1);
  const projX = a.x + t * dx;
  const projY = a.y + t * dy;
  return Math.hypot(p.x - projX, p.y - projY);
}

export function distanceToEdgeInPixels(
  clickPos: CoordinateSchema,
  points: readonly CoordinateSchema[],
  zoom: number,
): number {
  if (points.length === 0) {
    return Number.POSITIVE_INFINITY;
  }
  const clickPx = projectLatLngToWorldPixels(clickPos, zoom);
  if (points.length === 1) {
    const onlyPx = projectLatLngToWorldPixels(points[0], zoom);
    return Math.hypot(clickPx.x - onlyPx.x, clickPx.y - onlyPx.y);
  }

  let minDistance = Number.POSITIVE_INFINITY;
  let prevPx = projectLatLngToWorldPixels(points[0], zoom);
  for (let i = 1; i < points.length; i += 1) {
    const currPx = projectLatLngToWorldPixels(points[i], zoom);
    const dist = pointToSegmentDistancePx(clickPx, prevPx, currPx);
    if (dist < minDistance) {
      minDistance = dist;
    }
    prevPx = currPx;
  }
  return minDistance;
}

function safeDisplayLevel(
  displayLevel: DifficultyLevel | null | undefined,
  avgDifficulty: number | null | undefined,
): DifficultyLevel {
  if (displayLevel === 1 || displayLevel === 2 || displayLevel === 3) {
    return displayLevel;
  }
  if (typeof avgDifficulty === 'number' && Number.isFinite(avgDifficulty) && avgDifficulty >= 1 && avgDifficulty <= 3) {
    return difficultyToDisplayLevel(avgDifficulty);
  }
  return 1;
}

/**
 * Merges viewport `ACTIVE` edges with calculated route network segments (`source === 'network'`),
 * deduplicated by `edge_id`, strictly excluding external connector segments (`source === 'external'`).
 */
export function mergeRatableEdges(
  viewportEdges: readonly NetworkEdgeSchema[],
  routeSegments: readonly RouteSegmentSchema[],
): readonly RatableEdgeCandidate[] {
  const byEdgeId = new Map<number, RatableEdgeCandidate>();

  for (const edge of viewportEdges) {
    if (edge.points.length < 2) {
      continue;
    }
    byEdgeId.set(edge.edge_id, {
      edgeId: edge.edge_id,
      points: edge.points,
      avgDifficulty: edge.avg_difficulty,
      displayLevel: safeDisplayLevel(edge.display_level, edge.avg_difficulty),
      reportCount: edge.report_count,
      lengthM: edge.length_m,
      onActiveRoute: false,
    });
  }

  for (const segment of routeSegments) {
    if (segment.source !== 'network' || typeof segment.edge_id !== 'number' || segment.points.length < 2) {
      continue;
    }
    const existing = byEdgeId.get(segment.edge_id);
    if (existing) {
      byEdgeId.set(segment.edge_id, {
        ...existing,
        onActiveRoute: true,
      });
    } else {
      const avg = segment.avg_difficulty ?? 1;
      byEdgeId.set(segment.edge_id, {
        edgeId: segment.edge_id,
        points: segment.points,
        avgDifficulty: avg,
        displayLevel: safeDisplayLevel(segment.display_level, avg),
        reportCount: 0,
        lengthM: null,
        onActiveRoute: true,
      });
    }
  }

  return Array.from(byEdgeId.values());
}

/**
 * Returns all ratable edges within `tolerancePx` (default ~20px touch target) of `clickPos`
 * at the given `zoom` level, sorted nearest-first.
 */
export function findNearbyRatableEdges(
  clickPos: CoordinateSchema,
  candidates: readonly RatableEdgeCandidate[],
  zoom: number,
  tolerancePx: number = DEFAULT_EDGE_HIT_TOLERANCE_PX,
): readonly NearbyEdgeMatch[] {
  const matches: NearbyEdgeMatch[] = [];
  for (const edge of candidates) {
    const distancePx = distanceToEdgeInPixels(clickPos, edge.points, zoom);
    if (distancePx <= tolerancePx) {
      matches.push({ edge, distancePx });
    }
  }
  matches.sort((a, b) => a.distancePx - b.distancePx || a.edge.edgeId - b.edge.edgeId);
  return matches;
}

/**
 * Resolves a map click or edge tap in `Rate Trails` mode (AC-74, AC-97):
 * - 0 matches -> `{ kind: 'none' }`
 * - 1 match -> `{ kind: 'single', edge }`
 * - >= 2 matches -> `{ kind: 'ambiguous', candidates }`
 */
export function resolveEdgeClick(
  clickPos: CoordinateSchema,
  candidates: readonly RatableEdgeCandidate[],
  zoom: number,
  clickedEdgeId?: number,
  tolerancePx: number = DEFAULT_EDGE_HIT_TOLERANCE_PX,
): EdgeSelectionResolution {
  const nearby = [...findNearbyRatableEdges(clickPos, candidates, zoom, tolerancePx)];

  if (
    clickedEdgeId !== undefined &&
    !nearby.some((match) => match.edge.edgeId === clickedEdgeId)
  ) {
    const explicit = candidates.find((edge) => edge.edgeId === clickedEdgeId);
    if (explicit) {
      nearby.unshift({
        edge: explicit,
        distancePx: distanceToEdgeInPixels(clickPos, explicit.points, zoom),
      });
    }
  }

  if (nearby.length === 0) {
    return { kind: 'none' };
  }
  if (nearby.length === 1) {
    return { kind: 'single', edge: nearby[0].edge };
  }
  return { kind: 'ambiguous', candidates: nearby };
}
