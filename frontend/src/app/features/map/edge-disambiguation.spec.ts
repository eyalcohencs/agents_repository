import { describe, expect, it } from 'vitest';
import type { NetworkEdgeSchema, RouteSegmentSchema } from '../../api-client';
import {
  findNearbyRatableEdges,
  mergeRatableEdges,
  resolveEdgeClick,
} from './edge-disambiguation';

describe('Edge Disambiguation & Candidate Merging (AC-74, AC-76, AC-97)', () => {
  const viewportEdges: readonly NetworkEdgeSchema[] = [
    {
      edge_id: 10,
      avg_difficulty: 1.4,
      display_level: 1,
      report_count: 2,
      length_m: 1200,
      points: [
        { lat: 32.7, lng: 35.0 },
        { lat: 32.7, lng: 35.02 },
      ],
    },
    {
      edge_id: 11,
      avg_difficulty: 2.8,
      display_level: 3,
      report_count: 5,
      length_m: 1150,
      points: [
        { lat: 32.70015, lng: 35.0 },
        { lat: 32.70015, lng: 35.02 },
      ],
    },
  ];

  const routeSegments: readonly RouteSegmentSchema[] = [
    {
      source: 'external',
      provider_profile: 'driving-car',
      edge_id: null,
      points: [
        { lat: 32.69, lng: 35.0 },
        { lat: 32.7, lng: 35.0 },
      ],
    },
    {
      source: 'network',
      edge_id: 10,
      avg_difficulty: 1.4,
      display_level: 1,
      points: [
        { lat: 32.7, lng: 35.0 },
        { lat: 32.7, lng: 35.02 },
      ],
    },
    {
      source: 'network',
      edge_id: 99,
      avg_difficulty: 2.1,
      display_level: 2,
      points: [
        { lat: 32.75, lng: 35.05 },
        { lat: 32.76, lng: 35.06 },
      ],
    },
  ];

  it('merges viewport ACTIVE edges and route network segments deduplicated by edge_id, excluding external segments', () => {
    const merged = mergeRatableEdges(viewportEdges, routeSegments);
    expect(merged.map((e) => e.edgeId)).toEqual([10, 11, 99]);

    const edge10 = merged.find((e) => e.edgeId === 10)!;
    expect(edge10.onActiveRoute).toBe(true);
    expect(edge10.reportCount).toBe(2);

    const edge11 = merged.find((e) => e.edgeId === 11)!;
    expect(edge11.onActiveRoute).toBe(false);

    const edge99 = merged.find((e) => e.edgeId === 99)!;
    expect(edge99.onActiveRoute).toBe(true);
    expect(edge99.displayLevel).toBe(2);
  });

  it('preserves fresher viewport difficulty & displayLevel when merging with an older route segment snapshot', () => {
    const fresherViewport: readonly NetworkEdgeSchema[] = [
      {
        edge_id: 10,
        avg_difficulty: 2.9,
        display_level: 3,
        report_count: 8,
        length_m: 1200,
        points: [
          { lat: 32.7, lng: 35.0 },
          { lat: 32.7, lng: 35.02 },
        ],
      },
    ];
    const staleRoute: readonly RouteSegmentSchema[] = [
      {
        source: 'network',
        edge_id: 10,
        avg_difficulty: 1.2,
        display_level: 1,
        points: [
          { lat: 32.7, lng: 35.0 },
          { lat: 32.7, lng: 35.02 },
        ],
      },
    ];

    const merged = mergeRatableEdges(fresherViewport, staleRoute);
    expect(merged).toHaveLength(1);
    expect(merged[0].edgeId).toBe(10);
    expect(merged[0].onActiveRoute).toBe(true);
    expect(merged[0].avgDifficulty).toBe(2.9);
    expect(merged[0].displayLevel).toBe(3);
    expect(merged[0].reportCount).toBe(8);
  });

  it('returns single match when tapping one isolated edge and none when far away or on external connector', () => {
    const candidates = mergeRatableEdges(viewportEdges, routeSegments);

    // Tap directly on isolated route edge #99
    const single = resolveEdgeClick({ lat: 32.755, lng: 35.055 }, candidates, 14);
    expect(single.kind).toBe('single');
    if (single.kind === 'single') {
      expect(single.edge.edgeId).toBe(99);
    }

    // Tap directly on external connector (32.695, 35.0) at zoom 14 -> excluded, returns none
    const onExternal = resolveEdgeClick({ lat: 32.695, lng: 35.0 }, candidates, 14);
    expect(onExternal.kind).toBe('none');
  });

  it('returns ambiguous (>= 2 matches) when tapping between closely spaced edges at ~20px touch tolerance (AC-97)', () => {
    const candidates = mergeRatableEdges(viewportEdges, routeSegments);

    // Midpoint between parallel edges 10 (lat 32.7000) and 11 (lat 32.70015) at zoom 14
    const midpoint = { lat: 32.700075, lng: 35.01 };
    const nearby = findNearbyRatableEdges(midpoint, candidates, 14, 20);
    expect(nearby.map((m) => m.edge.edgeId)).toEqual([10, 11]);

    const resolution = resolveEdgeClick(midpoint, candidates, 14);
    expect(resolution.kind).toBe('ambiguous');
    if (resolution.kind === 'ambiguous') {
      expect(resolution.candidates).toHaveLength(2);
    }

    // Even when edgeSelect names edge 10 explicitly, nearby edge 11 still triggers disambiguation
    const fromEdgeSelect = resolveEdgeClick(midpoint, candidates, 14, 10);
    expect(fromEdgeSelect.kind).toBe('ambiguous');
  });
});
