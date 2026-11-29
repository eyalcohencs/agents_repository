import type { CoordinateSchema } from '../../api-client';
import type {
  OtMapAdapter,
  OtMapAdapterCallbacks,
  OtMapBounds,
  OtMapInitOptions,
  OtMapMarker,
  OtMapRenderPolyline,
  OtMapViewport,
} from './map.models';

function clamp(value: number, min: number, max: number): number {
  return Math.min(Math.max(value, min), max);
}

function computeBounds(center: CoordinateSchema, zoom: number): OtMapBounds {
  // Approximate degree span scaled by zoom level for headless/jsdom viewports.
  const halfLatSpan = 180 / Math.pow(2, zoom + 1);
  const halfLngSpan = 360 / Math.pow(2, zoom + 1);
  return {
    south: center.lat - halfLatSpan,
    west: center.lng - halfLngSpan,
    north: center.lat + halfLatSpan,
    east: center.lng + halfLngSpan,
  };
}

/**
 * Zero-dependency headless/Canvas map adapter used as the default fallback
 * when Leaflet is not registered via `OT_LEAFLET_FACTORY` (e.g., jsdom tests
 * and builds prior to T-025/T-029 Leaflet wiring).
 */
export class HeadlessCanvasMapAdapter implements OtMapAdapter {
  readonly engine = 'headless' as const;
  readonly preferCanvas: boolean;
  readonly tileUrl: string;

  private center: CoordinateSchema;
  private zoom: number;
  private readonly minZoom: number;
  private readonly maxZoom: number;
  private markers: readonly OtMapMarker[] = [];
  private polylines: readonly OtMapRenderPolyline[] = [];
  private readonly canvas: HTMLCanvasElement | null;
  private destroyed = false;

  constructor(
    private readonly container: HTMLElement,
    options: OtMapInitOptions,
    private readonly callbacks: OtMapAdapterCallbacks,
  ) {
    this.center = { ...options.center };
    this.minZoom = options.minZoom;
    this.maxZoom = options.maxZoom;
    this.zoom = clamp(options.zoom, this.minZoom, this.maxZoom);
    this.tileUrl = options.tileUrl;
    this.preferCanvas = options.preferCanvas;

    this.container.dataset['mapEngine'] = this.engine;
    this.container.dataset['tileUrl'] = this.tileUrl;
    this.container.dataset['preferCanvas'] = String(this.preferCanvas);

    const doc = this.container.ownerDocument;
    if (doc) {
      const canvas = doc.createElement('canvas');
      canvas.className = 'ot-map-headless-canvas';
      canvas.setAttribute('aria-hidden', 'true');
      this.container.appendChild(canvas);
      this.canvas = canvas;
    } else {
      this.canvas = null;
    }

    this.container.addEventListener('click', this.handleContainerClick);
    this.syncAttributes();
  }

  setView(center: CoordinateSchema, zoom?: number): void {
    if (this.destroyed) {
      return;
    }
    const nextZoom = zoom !== undefined ? clamp(zoom, this.minZoom, this.maxZoom) : this.zoom;
    if (
      this.center.lat === center.lat &&
      this.center.lng === center.lng &&
      this.center.ele === center.ele &&
      this.zoom === nextZoom
    ) {
      return;
    }
    this.center = { lat: center.lat, lng: center.lng, ele: center.ele };
    this.zoom = nextZoom;
    this.syncAttributes();
    this.callbacks.onViewportChange(this.getViewport());
  }

  setZoom(zoom: number): void {
    if (this.destroyed) {
      return;
    }
    const clamped = clamp(zoom, this.minZoom, this.maxZoom);
    if (clamped === this.zoom) {
      return;
    }
    this.zoom = clamped;
    this.syncAttributes();
    this.callbacks.onViewportChange(this.getViewport());
  }

  fitBounds(bounds: OtMapBounds): void {
    if (this.destroyed) {
      return;
    }
    const centerLat = (bounds.south + bounds.north) / 2;
    const centerLng = (bounds.west + bounds.east) / 2;
    const latSpan = Math.max(Math.abs(bounds.north - bounds.south), 0.0005);
    const estimatedZoom = Math.round(Math.log2(180 / latSpan));
    this.setView({ lat: centerLat, lng: centerLng }, estimatedZoom);
  }

  getViewport(): OtMapViewport {
    return {
      center: { ...this.center },
      zoom: this.zoom,
      bounds: computeBounds(this.center, this.zoom),
    };
  }

  setMarkers(markers: readonly OtMapMarker[]): void {
    this.markers = markers;
    this.syncAttributes();
  }

  setPolylines(polylines: readonly OtMapRenderPolyline[]): void {
    this.polylines = polylines;
    this.syncAttributes();
  }

  invalidateSize(): void {
    if (this.destroyed || !this.canvas) {
      return;
    }
    this.canvas.width = this.container.clientWidth || 640;
    this.canvas.height = this.container.clientHeight || 400;
  }

  destroy(): void {
    if (this.destroyed) {
      return;
    }
    this.destroyed = true;
    this.container.removeEventListener('click', this.handleContainerClick);
    if (this.canvas && this.canvas.parentElement === this.container) {
      this.container.removeChild(this.canvas);
    }
  }

  private readonly handleContainerClick = (event: MouseEvent): void => {
    if (this.destroyed) {
      return;
    }
    const rect = this.container.getBoundingClientRect();
    const bounds = computeBounds(this.center, this.zoom);
    let position: CoordinateSchema = { ...this.center };

    if (rect.width > 0 && rect.height > 0) {
      const ratioX = clamp((event.clientX - rect.left) / rect.width, 0, 1);
      const ratioY = clamp((event.clientY - rect.top) / rect.height, 0, 1);
      position = {
        lat: bounds.north - ratioY * (bounds.north - bounds.south),
        lng: bounds.west + ratioX * (bounds.east - bounds.west),
      };
    }

    this.callbacks.onMapClick(position);
  };

  private syncAttributes(): void {
    this.container.dataset['zoom'] = String(this.zoom);
    this.container.dataset['centerLat'] = this.center.lat.toFixed(6);
    this.container.dataset['centerLng'] = this.center.lng.toFixed(6);
    this.container.dataset['markerCount'] = String(this.markers.length);
    this.container.dataset['polylineCount'] = String(this.polylines.length);
  }
}

export function createHeadlessMapAdapter(
  container: HTMLElement,
  options: OtMapInitOptions,
  callbacks: OtMapAdapterCallbacks,
): OtMapAdapter {
  return new HeadlessCanvasMapAdapter(container, options, callbacks);
}
