import { describe, expect, it, vi } from 'vitest';
import { EXTERNAL_CONNECTOR_STYLE, ISRAEL_DEFAULT_CENTER, MAP_ZOOM_BOUNDS } from '../contracts';
import { createLeafletMapAdapter } from './leaflet-map.adapter';
import { ISRAEL_HIKING_TILE_URL } from './map.models';

describe('LeafletMapAdapter', () => {
  it('mounts Leaflet into the container, renders markers/polylines, and cleans up on destroy', () => {
    const container = document.createElement('div');
    Object.defineProperty(container, 'clientWidth', { value: 800, configurable: true });
    Object.defineProperty(container, 'clientHeight', { value: 600, configurable: true });
    document.body.appendChild(container);

    const onViewportChange = vi.fn();
    const onMapClick = vi.fn();
    const onEdgeClick = vi.fn();

    const adapter = createLeafletMapAdapter(
      container,
      {
        center: ISRAEL_DEFAULT_CENTER,
        zoom: MAP_ZOOM_BOUNDS.defaultZoom,
        minZoom: MAP_ZOOM_BOUNDS.min,
        maxZoom: MAP_ZOOM_BOUNDS.max,
        tileUrl: ISRAEL_HIKING_TILE_URL,
        preferCanvas: false,
        externalConnectorStyle: EXTERNAL_CONNECTOR_STYLE,
      },
      { onViewportChange, onMapClick, onEdgeClick },
    );

    expect(adapter.engine).toBe('leaflet');
    expect(container.dataset['mapEngine']).toBe('leaflet');
    expect(container.classList.contains('leaflet-container')).toBe(true);
    expect(container.querySelector('.leaflet-pane')).not.toBeNull();

    const viewport = adapter.getViewport();
    expect(viewport.center.lat).toBeCloseTo(ISRAEL_DEFAULT_CENTER.lat, 4);
    expect(viewport.center.lng).toBeCloseTo(ISRAEL_DEFAULT_CENTER.lng, 4);
    expect(viewport.zoom).toBe(MAP_ZOOM_BOUNDS.defaultZoom);

    adapter.setMarkers([
      { id: 'start', position: ISRAEL_DEFAULT_CENTER, kind: 'start', label: 'Start' },
    ]);
    adapter.setPolylines([
      {
        id: 'edge-1',
        edgeId: 1,
        points: [
          { lat: 32.6, lng: 35.0 },
          { lat: 32.61, lng: 35.01 },
        ],
        color: '#2e7d32',
        weight: 5,
        opacity: 0.9,
      },
    ]);

    adapter.setZoom(25);
    expect(adapter.getViewport().zoom).toBe(MAP_ZOOM_BOUNDS.max);

    adapter.destroy();
    expect(container.querySelector('.leaflet-pane')).toBeNull();
    container.remove();
  });
});
