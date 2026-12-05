import type {
  CoordinateSchema,
  DifficultyLevel,
  UploadPreviewSegmentSchema,
} from '../../api-client';
import { ISRAEL_DEFAULT_CENTER, difficultyColor } from '../../shared/contracts';
import type { OtMapBounds, OtMapPolyline } from '../../shared/map';

export const NEUTRAL_UPLOAD_PREVIEW_COLOR = '#334155';

const MIN_BOUNDS_SPAN_DEG = 0.002;

/**
 * Converts server-verified `<trkseg>` preview segments into separate map polylines
 * so disconnected segments preserve gaps without synthetic bridging lines (AC-54).
 */
export function buildPreviewPolylines(
  uploadId: string,
  segments: readonly UploadPreviewSegmentSchema[],
  selectedDifficulty: DifficultyLevel | null,
): readonly OtMapPolyline[] {
  const color =
    selectedDifficulty !== null ? difficultyColor(selectedDifficulty) : NEUTRAL_UPLOAD_PREVIEW_COLOR;

  return segments
    .filter((segment) => segment.points.length > 0)
    .map((segment) => ({
      id: `upload-preview-${uploadId}-seg-${segment.segment_index}`,
      points: segment.points,
      source: 'network' as const,
      displayLevel: selectedDifficulty ?? undefined,
      color,
      weight: 5,
      opacity: 0.95,
    }));
}

export function computeSegmentsBounds(
  segments: readonly UploadPreviewSegmentSchema[],
): OtMapBounds | null {
  let south = Number.POSITIVE_INFINITY;
  let north = Number.NEGATIVE_INFINITY;
  let west = Number.POSITIVE_INFINITY;
  let east = Number.NEGATIVE_INFINITY;
  let hasPoint = false;

  for (const segment of segments) {
    for (const point of segment.points) {
      if (!Number.isFinite(point.lat) || !Number.isFinite(point.lng)) {
        continue;
      }
      hasPoint = true;
      if (point.lat < south) south = point.lat;
      if (point.lat > north) north = point.lat;
      if (point.lng < west) west = point.lng;
      if (point.lng > east) east = point.lng;
    }
  }

  if (!hasPoint) {
    return null;
  }

  const latPad = north - south < MIN_BOUNDS_SPAN_DEG ? MIN_BOUNDS_SPAN_DEG / 2 : 0;
  const lngPad = east - west < MIN_BOUNDS_SPAN_DEG ? MIN_BOUNDS_SPAN_DEG / 2 : 0;

  return {
    south: south - latPad,
    west: west - lngPad,
    north: north + latPad,
    east: east + lngPad,
  };
}

export function computeSegmentsCenter(
  segments: readonly UploadPreviewSegmentSchema[],
): CoordinateSchema {
  const bounds = computeSegmentsBounds(segments);
  if (!bounds) {
    return ISRAEL_DEFAULT_CENTER;
  }
  return {
    lat: (bounds.south + bounds.north) / 2,
    lng: (bounds.west + bounds.east) / 2,
  };
}

/**
 * Generates an RFC 4122 v4 UUID for `Idempotency-Key` headers.
 */
export function createIdempotencyKey(): string {
  const webCrypto = globalThis.crypto;
  if (webCrypto && typeof webCrypto.randomUUID === 'function') {
    return webCrypto.randomUUID();
  }

  const bytes = new Uint8Array(16);
  if (webCrypto && typeof webCrypto.getRandomValues === 'function') {
    webCrypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;

  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0'));
  return `${hex.slice(0, 4).join('')}-${hex.slice(4, 6).join('')}-${hex.slice(6, 8).join('')}-${hex.slice(8, 10).join('')}-${hex.slice(10, 16).join('')}`;
}
