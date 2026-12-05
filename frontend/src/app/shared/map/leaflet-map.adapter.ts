import * as L from 'leaflet';
import type { CoordinateSchema } from '../../api-client';
import type {
  OtMapAdapter,
  OtMapAdapterCallbacks,
  OtMapBounds,
  OtMapInitOptions,
  OtMapMarker,
  OtMapMarkerKind,
  OtMapRenderPolyline,
  OtMapViewport,
} from './map.models';

const MARKER_COLORS: Record<OtMapMarkerKind, string> = {
  start: '#16a34a',
  finish: '#dc2626',
  search: '#2563eb',
  node: '#475569',
  custom: '#d97706',
};

const MARKER_RADIUS: Record<OtMapMarkerKind, number> = {
  start: 8,
  finish: 8,
  search: 8,
  node: 6,
  custom: 7,
};

function clamp(value: number, min: number, max: number): number {
  return Math.min(Math.max(value, min), max);
}

/**
 * Leaflet-backed `OtMapAdapter` rendering Israel Hiking Map tiles, markers,
 * difficulty-colored polylines, and interactive edge/map clicks.
 */
export class LeafletMapAdapter implements OtMapAdapter {
  readonly engine = 'leaflet' as const;
  readonly preferCanvas: boolean;
  readonly tileUrl: string;

  private readonly map: L.Map;
  private readonly markerLayer: L.LayerGroup;
  private readonly polylineLayer: L.LayerGroup;
  private readonly minZoom: number;
  private readonly maxZoom: number;
  private readonly resizeObserver: ResizeObserver | null = null;
  private destroyed = false;

  constructor(
    private readonly container: HTMLElement,
    options: OtMapInitOptions,
    private readonly callbacks: OtMapAdapterCallbacks,
  ) {
    this.minZoom = options.minZoom;
    this.maxZoom = options.maxZoom;
    this.tileUrl = options.tileUrl;
    this.preferCanvas = options.preferCanvas;

    this.container.dataset['mapEngine'] = this.engine;
    this.container.dataset['tileUrl'] = this.tileUrl;
    this.container.dataset['preferCanvas'] = String(this.preferCanvas);

    const initialZoom = clamp(options.zoom, this.minZoom, this.maxZoom);

    this.map = L.map(this.container, {
      center: [options.center.lat, options.center.lng],
      zoom: initialZoom,
      minZoom: this.minZoom,
      maxZoom: this.maxZoom,
      preferCanvas: this.preferCanvas,
      zoomControl: false,
    });

    L.control.zoom({ position: 'bottomright' }).addTo(this.map);

    L.tileLayer(this.tileUrl, {
      minZoom: this.minZoom,
      maxZoom: this.maxZoom,
      attribution: '&copy; OpenStreetMap contributors &copy; Israel Hiking Map',
    }).addTo(this.map);

    this.polylineLayer = L.layerGroup().addTo(this.map);
    this.markerLayer = L.layerGroup().addTo(this.map);

    this.map.on('moveend', this.handleMoveEnd);
    this.map.on('click', this.handleMapClick);

    if (typeof ResizeObserver !== 'undefined') {
      this.resizeObserver = new ResizeObserver(() => {
        if (!this.destroyed) {
          this.map.invalidateSize();
        }
      });
      this.resizeObserver.observe(this.container);
    }

    queueMicrotask(() => {
      if (!this.destroyed) {
        this.map.invalidateSize();
      }
    });
  }

  setView(center: CoordinateSchema, zoom?: number): void {
    if (this.destroyed) {
      return;
    }
    const targetZoom =
      zoom !== undefined ? clamp(zoom, this.minZoom, this.maxZoom) : this.map.getZoom();
    this.map.setView([center.lat, center.lng], targetZoom);
  }

  setZoom(zoom: number): void {
    if (this.destroyed) {
      return;
    }
    const clamped = clamp(zoom, this.minZoom, this.maxZoom);
    if (clamped !== this.map.getZoom()) {
      this.map.setZoom(clamped);
    }
  }

  fitBounds(bounds: OtMapBounds): void {
    if (this.destroyed) {
      return;
    }
    const leafletBounds = L.latLngBounds(
      [bounds.south, bounds.west],
      [bounds.north, bounds.east],
    );
    if (leafletBounds.isValid()) {
      this.map.fitBounds(leafletBounds, { maxZoom: this.maxZoom });
    }
  }

  getViewport(): OtMapViewport {
    const center = this.map.getCenter();
    const bounds = this.map.getBounds();
    return {
      center: { lat: center.lat, lng: center.lng },
      zoom: this.map.getZoom(),
      bounds: {
        south: bounds.getSouth(),
        west: bounds.getWest(),
        north: bounds.getNorth(),
        east: bounds.getEast(),
      },
    };
  }

  setMarkers(markers: readonly OtMapMarker[]): void {
    if (this.destroyed) {
      return;
    }
    this.markerLayer.clearLayers();
    for (const marker of markers) {
      const circle = L.circleMarker([marker.position.lat, marker.position.lng], {
        radius: MARKER_RADIUS[marker.kind],
        color: '#ffffff',
        weight: 2,
        fillColor: MARKER_COLORS[marker.kind],
        fillOpacity: 0.95,
      });
      if (marker.label) {
        circle.bindTooltip(marker.label);
      }
      circle.addTo(this.markerLayer);
    }
  }

  setPolylines(polylines: readonly OtMapRenderPolyline[]): void {
    if (this.destroyed) {
      return;
    }
    this.polylineLayer.clearLayers();
    for (const line of polylines) {
      if (line.points.length === 0) {
        continue;
      }
      const latLngs: L.LatLngExpression[] = line.points.map((p) => [p.lat, p.lng]);
      const polyline = L.polyline(latLngs, {
        color: line.color,
        weight: line.weight,
        opacity: line.opacity,
        dashArray: line.dashArray,
      });
      if (line.edgeId !== undefined) {
        const edgeId = line.edgeId;
        polyline.on('click', (event: L.LeafletMouseEvent) => {
          L.DomEvent.stopPropagation(event);
          this.callbacks.onEdgeClick(edgeId, {
            lat: event.latlng.lat,
            lng: event.latlng.lng,
          });
        });
      }
      polyline.addTo(this.polylineLayer);
    }
  }

  invalidateSize(): void {
    if (!this.destroyed) {
      this.map.invalidateSize();
    }
  }

  destroy(): void {
    if (this.destroyed) {
      return;
    }
    this.destroyed = true;
    this.resizeObserver?.disconnect();
    this.map.off('moveend', this.handleMoveEnd);
    this.map.off('click', this.handleMapClick);
    this.map.remove();
  }

  private readonly handleMoveEnd = (): void => {
    if (!this.destroyed) {
      this.callbacks.onViewportChange(this.getViewport());
    }
  };

  private readonly handleMapClick = (event: L.LeafletMouseEvent): void => {
    if (!this.destroyed) {
      this.callbacks.onMapClick({
        lat: event.latlng.lat,
        lng: event.latlng.lng,
      });
    }
  };
}

export function createLeafletMapAdapter(
  container: HTMLElement,
  options: OtMapInitOptions,
  callbacks: OtMapAdapterCallbacks,
): OtMapAdapter {
  return new LeafletMapAdapter(container, options, callbacks);
}
