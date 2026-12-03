import { describe, expect, it } from 'vitest';
import type { NetworkEdgeSchema, RouteSegmentSchema } from '../../api-client';
import {
  DEFAULT_EDGE_HIT_TOLERANCE_PX,
  distanceToEdgeInPixels,
  findNearbyRatableEdges,
  mergeRatableEdges,
  projectLatLngToWorldPixels,
  resolveEdgeClick,
  type RatableEdgeCandidate,
} from './edge-disambiguation';

describe('QA: Edge Disambiguation & Ratable Edge Merging (AC-74, AC-76, AC-97)', () => {
  describe('mergeRatableEdges — viewport ACTIVE + route network dedup, external excluded (AC-74, AC-76)', () => {
    it('merges viewport ACTIVE edges and route network segments deduplicated by edge_id and strictly excludes external segments', () => {
      const viewportEdges: readonly NetworkEdgeSchema[] = [
        {
          edge_id: 100,
          avg_difficulty: 1.2,
          display_level: 1,
          report_count: 4,
          length_m: 850,
          points: [
            { lat: 32.7, lng: 35.0 },
            { lat: 32.7, lng: 35.01 },
          ],
        },
        {
          edge_id: 200,
          avg_difficulty: 2.7,
          display_level: 3,
          report_count: 9,
          length_m: 1400,
          points: [
            { lat: 32.71, lng: 35.0 },
            { lat: 32.71, lng: 35.01 },
          ],
        },
      ];

      const routeSegments: readonly RouteSegmentSchema[] = [
        // External connector with null edge_id -> MUST be excluded
        {
          source: 'external',
          provider_profile: 'driving-car',
          edge_id: null,
          points: [
            { lat: 32.69, lng: 35.0 },
            { lat: 32.7, lng: 35.0 },
          ],
        },
        // External connector even if edge_id were erroneously numeric -> MUST STILL be excluded
        {
          source: 'external',
          provider_profile: 'driving-car',
          edge_id: 999,
          avg_difficulty: 2,
          display_level: 2,
          points: [
            { lat: 32.68, lng: 35.0 },
            { lat: 32.69, lng: 35.0 },
          ],
        },
        // Shared network edge #100 with stale difficulty from an earlier route snapshot
        {
          source: 'network',
          edge_id: 100,
          avg_difficulty: 1.8,
          display_level: 2,
          points: [
            { lat: 32.7, lng: 35.0 },
            { lat: 32.7, lng: 35.01 },
          ],
        },
        // Route-only network edge #300 (not in viewport cache)
        {
          source: 'network',
          edge_id: 300,
          avg_difficulty: 2.5,
          display_level: null, // derived from avg_difficulty >= 2.5 -> 3
          points: [
            { lat: 32.75, lng: 35.05 },
            { lat: 32.76, lng: 35.06 },
          ],
        },
        // Duplicate traversal of route edge #300 (e.g. out-and-back) -> deduplicated
        {
          source: 'network',
          edge_id: 300,
          avg_difficulty: 2.5,
          display_level: 3,
          points: [
            { lat: 32.76, lng: 35.06 },
            { lat: 32.75, lng: 35.05 },
          ],
        },
        // Network segment missing edge_id -> excluded
        {
          source: 'network',
          edge_id: null,
          points: [
            { lat: 32.77, lng: 35.07 },
            { lat: 32.78, lng: 35.08 },
          ],
        },
      ];

      const merged = mergeRatableEdges(viewportEdges, routeSegments);
      expect(merged.map((e) => e.edgeId)).toEqual([100, 200, 300]);

      const edge100 = merged.find((e) => e.edgeId === 100)!;
      expect(edge100.onActiveRoute).toBe(true);
      expect(edge100.reportCount).toBe(4);
      expect(edge100.lengthM).toBe(850);
      expect(edge100.avgDifficulty).toBe(1.2);
      expect(edge100.displayLevel).toBe(1);

      const edge200 = merged.find((e) => e.edgeId === 200)!;
      expect(edge200.onActiveRoute).toBe(false);
      expect(edge200.reportCount).toBe(9);
      expect(edge200.displayLevel).toBe(3);

      const edge300 = merged.find((e) => e.edgeId === 300)!;
      expect(edge300.onActiveRoute).toBe(true);
      expect(edge300.reportCount).toBe(0);
      expect(edge300.lengthM).toBeNull();
      expect(edge300.displayLevel).toBe(3);
    });

    it('skips degenerate edges/segments with fewer than 2 points and preserves viewport difficulty when route segment omits it', () => {
      const viewportEdges: readonly NetworkEdgeSchema[] = [
        {
          edge_id: 1,
          avg_difficulty: 2.2,
          display_level: 2,
          report_count: 3,
          length_m: 500,
          points: [{ lat: 32.7, lng: 35.0 }], // only 1 point -> skipped
        },
        {
          edge_id: 2,
          avg_difficulty: 2.6,
          display_level: 3,
          report_count: 6,
          length_m: 600,
          points: [
            { lat: 32.7, lng: 35.0 },
            { lat: 32.7, lng: 35.01 },
          ],
        },
      ];

      const routeSegments: readonly RouteSegmentSchema[] = [
        {
          source: 'network',
          edge_id: 2,
          avg_difficulty: null,
          display_level: null,
          points: [
            { lat: 32.7, lng: 35.0 },
            { lat: 32.7, lng: 35.01 },
          ],
        },
        {
          source: 'network',
          edge_id: 3,
          avg_difficulty: 1.49,
          display_level: null,
          points: [{ lat: 32.72, lng: 35.02 }], // only 1 point -> skipped
        },
        {
          source: 'network',
          edge_id: 4,
          avg_difficulty: null,
          display_level: null,
          points: [
            { lat: 32.73, lng: 35.03 },
            { lat: 32.74, lng: 35.04 },
          ],
        },
      ];

      const merged = mergeRatableEdges(viewportEdges, routeSegments);
      expect(merged.map((e) => e.edgeId)).toEqual([2, 4]);

      expect(merged[0].avgDifficulty).toBe(2.6);
      expect(merged[0].displayLevel).toBe(3);
      expect(merged[0].onActiveRoute).toBe(true);

      // Edge #4 falls back safely to avgDifficulty 1, displayLevel 1
      expect(merged[1].avgDifficulty).toBe(1);
      expect(merged[1].displayLevel).toBe(1);
      expect(merged[1].onActiveRoute).toBe(true);
    });
  });

  describe('Web Mercator pixel projection and polyline distance geometry', () => {
    it('doubles pixel coordinates and distances per +1 zoom level', () => {
      const a = { lat: 32.7, lng: 35.0 };
      const b = { lat: 32.705, lng: 35.005 };

      const p12 = projectLatLngToWorldPixels(a, 12);
      const p13 = projectLatLngToWorldPixels(a, 13);
      expect(p13.x).toBeCloseTo(p12.x * 2, 6);
      expect(p13.y).toBeCloseTo(p12.y * 2, 6);

      const d12 = distanceToEdgeInPixels(a, [b], 12);
      const d14 = distanceToEdgeInPixels(a, [b], 14);
      expect(d14).toBeCloseTo(d12 * 4, 6);
    });

    it('handles empty points, single-point, degenerate zero-length segment, and endpoint clamping', () => {
      const origin = { lat: 32.7, lng: 35.0 };
      expect(distanceToEdgeInPixels(origin, [], 14)).toBe(Number.POSITIVE_INFINITY);
      expect(distanceToEdgeInPixels(origin, [origin], 14)).toBe(0);

      // Degenerate zero-length segment must not produce NaN
      const degDist = distanceToEdgeInPixels(
        { lat: 32.701, lng: 35.0 },
        [origin, origin],
        14,
      );
      expect(Number.isFinite(degDist)).toBe(true);
      expect(degDist).toBeGreaterThan(0);

      // Click past segment end clamps to endpoint, not infinite line extension
      const segStart = { lat: 32.7, lng: 35.0 };
      const segEnd = { lat: 32.7, lng: 35.01 };
      const beyondEnd = { lat: 32.7, lng: 35.02 };
      const distToSegment = distanceToEdgeInPixels(beyondEnd, [segStart, segEnd], 14);
      const distToEndpoint = distanceToEdgeInPixels(beyondEnd, [segEnd], 14);
      expect(distToSegment).toBeCloseTo(distToEndpoint, 6);
      expect(distToSegment).toBeGreaterThan(0);
    });
  });

  describe('Zoom-aware ~20px hit tolerance and disambiguation resolution (AC-74, AC-97)', () => {
    const makeCandidate = (edgeId: number, lat: number, onActiveRoute = false): RatableEdgeCandidate => ({
      edgeId,
      points: [
        { lat, lng: 35.0 },
        { lat, lng: 35.02 },
      ],
      avgDifficulty: 2,
      displayLevel: 2,
      reportCount: 1,
      lengthM: 1000,
      onActiveRoute,
    });

    it('uses 20px default tolerance and changes match set across zoom levels for fixed geographic spacing', () => {
      expect(DEFAULT_EDGE_HIT_TOLERANCE_PX).toBe(20);

      // Two parallel edges separated by 0.002 deg lat (~222m):
      // At zoom 12: ~6.92 px apart (both well within 20px when clicking edge 10)
      // At zoom 15: ~55.38 px apart (only clicked edge 10 is within 20px)
      const edge10 = makeCandidate(10, 32.7);
      const edge11 = makeCandidate(11, 32.702);
      const candidates = [edge10, edge11];

      const clickOnEdge10 = { lat: 32.7, lng: 35.01 };

      // Zoom 12: neighbor is < 20px away -> ambiguous (2 matches)
      const resZoom12 = resolveEdgeClick(clickOnEdge10, candidates, 12);
      expect(resZoom12.kind).toBe('ambiguous');
      if (resZoom12.kind === 'ambiguous') {
        expect(resZoom12.candidates.map((m) => m.edge.edgeId)).toEqual([10, 11]);
        expect(resZoom12.candidates[0].distancePx).toBeCloseTo(0, 6);
        expect(resZoom12.candidates[1].distancePx).toBeLessThanOrEqual(20);
      }

      // Zoom 15: same click on edge 10, neighbor is now > 20px away -> single match
      const resZoom15 = resolveEdgeClick(clickOnEdge10, candidates, 15);
      expect(resZoom15.kind).toBe('single');
      if (resZoom15.kind === 'single') {
        expect(resZoom15.edge.edgeId).toBe(10);
      }

      // Midpoint at zoom 15 is ~27.7px from both edges (> 20px) -> none
      const midpoint = { lat: 32.701, lng: 35.01 };
      expect(resolveEdgeClick(midpoint, candidates, 15)).toEqual({ kind: 'none' });
      // Same midpoint at zoom 12 is ~3.46px from both edges (<= 20px) -> ambiguous
      const midZoom12 = resolveEdgeClick(midpoint, candidates, 12);
      expect(midZoom12.kind).toBe('ambiguous');
    });

    it('sorts nearby matches nearest-first with deterministic ascending edgeId tie-breaker', () => {
      const edge50 = makeCandidate(50, 32.7001);
      const edge12 = makeCandidate(12, 32.7001); // identical geometry to 50 -> exact distance tie
      const edge30 = makeCandidate(30, 32.70002); // closer to click

      const click = { lat: 32.7, lng: 35.01 };
      const nearby = findNearbyRatableEdges(click, [edge50, edge12, edge30], 14, 20);

      // 30 is closest; 12 and 50 tie on distance so 12 comes before 50
      expect(nearby.map((m) => m.edge.edgeId)).toEqual([30, 12, 50]);

      const resolved = resolveEdgeClick(click, [edge50, edge12, edge30], 14);
      expect(resolved.kind).toBe('ambiguous');
      if (resolved.kind === 'ambiguous') {
        expect(resolved.candidates).toHaveLength(3);
        expect(resolved.candidates.map((m) => m.edge.edgeId)).toEqual([30, 12, 50]);
      }
    });

    it('respects exact <= tolerancePx boundary (inclusive at tolerance, excluded just beyond)', () => {
      const edge = makeCandidate(7, 32.7);
      const click = { lat: 32.701, lng: 35.01 };
      const exactDist = distanceToEdgeInPixels(click, edge.points, 14);

      expect(findNearbyRatableEdges(click, [edge], 14, exactDist)).toHaveLength(1);
      expect(findNearbyRatableEdges(click, [edge], 14, exactDist - 0.0001)).toHaveLength(0);
    });

    it('handles explicit clickedEdgeId cleanly (no duplication, includes explicit outside tolerance, ignores unknown)', () => {
      const edgeA = makeCandidate(1, 32.7);
      const edgeB = makeCandidate(2, 32.71); // far away at zoom 14
      const candidates = [edgeA, edgeB];

      // 1) clickedEdgeId already matched as only nearby edge -> remains single (no duplicate)
      const alreadySingle = resolveEdgeClick({ lat: 32.7, lng: 35.01 }, candidates, 14, 1);
      expect(alreadySingle).toEqual({ kind: 'single', edge: edgeA });

      // 2) clickedEdgeId exists in candidates but click was far from all edges -> resolves to single explicit edge
      const farClick = { lat: 32.8, lng: 35.2 };
      const explicitOnly = resolveEdgeClick(farClick, candidates, 14, 2);
      expect(explicitOnly).toEqual({ kind: 'single', edge: edgeB });

      // 3) clickedEdgeId is edgeB (outside tolerance) while edgeA is within tolerance -> ambiguous with both
      const explicitPlusNearby = resolveEdgeClick({ lat: 32.7, lng: 35.01 }, candidates, 14, 2);
      expect(explicitPlusNearby.kind).toBe('ambiguous');
      if (explicitPlusNearby.kind === 'ambiguous') {
        expect(explicitPlusNearby.candidates.map((m) => m.edge.edgeId)).toEqual([2, 1]);
      }

      // 4) clickedEdgeId does not exist (e.g. external segment) and no ratable edge nearby -> none
      const unknownExplicit = resolveEdgeClick(farClick, candidates, 14, 9999);
      expect(unknownExplicit).toEqual({ kind: 'none' });
    });

    it('returns none when clicking directly on an excluded external connector from merged route + viewport candidates', () => {
      const merged = mergeRatableEdges(
        [
          {
            edge_id: 42,
            avg_difficulty: 2,
            display_level: 2,
            report_count: 1,
            length_m: 900,
            points: [
              { lat: 32.75, lng: 35.05 },
              { lat: 32.76, lng: 35.06 },
            ],
          },
        ],
        [
          {
            source: 'external',
            provider_profile: 'driving-car',
            edge_id: null,
            points: [
              { lat: 32.6, lng: 35.0 },
              { lat: 32.62, lng: 35.0 },
            ],
          },
        ],
      );

      // Click directly on external connector midpoint
      expect(resolveEdgeClick({ lat: 32.61, lng: 35.0 }, merged, 14)).toEqual({ kind: 'none' });
      // Click directly on active network edge
      const onNetwork = resolveEdgeClick({ lat: 32.755, lng: 35.055 }, merged, 14);
      expect(onNetwork.kind).toBe('single');
      if (onNetwork.kind === 'single') {
        expect(onNetwork.edge.edgeId).toBe(42);
      }
    });
  });
});
