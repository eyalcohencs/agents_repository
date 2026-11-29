import { TestBed } from '@angular/core/testing';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  EXTERNAL_CONNECTOR_STYLE,
  ISRAEL_DEFAULT_CENTER,
  MAP_ZOOM_BOUNDS,
  difficultyColor,
  type MapInteractionMode,
} from '../contracts';
import {
  ISRAEL_HIKING_TILE_URL,
  OT_LEAFLET_FACTORY,
  OtMapComponent,
  type OtMapAdapter,
  type OtMapAdapterCallbacks,
  type OtMapEdge,
  type OtMapEdgeClickEvent,
  type OtMapInitOptions,
  type OtMapPolyline,
  type OtMapRenderPolyline,
} from './index';

describe('OtMapComponent (AC-16, AC-32)', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it('initializes with Israel center (32.6, 35.0), zoom 13, bounds 7..16, Israel Hiking tiles, and preferCanvas', () => {
    TestBed.configureTestingModule({ imports: [OtMapComponent] });
    const fixture = TestBed.createComponent(OtMapComponent);
    fixture.detectChanges();

    const component = fixture.componentInstance;
    const viewport = component.getViewport();
    expect(viewport?.center.lat).toBeCloseTo(ISRAEL_DEFAULT_CENTER.lat, 4);
    expect(viewport?.center.lng).toBeCloseTo(ISRAEL_DEFAULT_CENTER.lng, 4);
    expect(viewport?.zoom).toBe(MAP_ZOOM_BOUNDS.defaultZoom);

    const canvasHost = fixture.nativeElement.querySelector('.ot-map-canvas') as HTMLElement;
    expect(canvasHost.dataset['tileUrl']).toBe(ISRAEL_HIKING_TILE_URL);
    expect(canvasHost.dataset['preferCanvas']).toBe('true');

    // Zoom bounds clamping
    component.setZoom(3);
    expect(component.getViewport()?.zoom).toBe(MAP_ZOOM_BOUNDS.min);

    component.setZoom(22);
    expect(component.getViewport()?.zoom).toBe(MAP_ZOOM_BOUNDS.max);
  });

  it('delegates to custom OT_LEAFLET_FACTORY with exact difficulty colors and external connector dashed style', () => {
    let capturedOptions: OtMapInitOptions | null = null;
    let capturedCallbacks: OtMapAdapterCallbacks | null = null;
    let lastPolylines: readonly OtMapRenderPolyline[] = [];

    const mockAdapter: OtMapAdapter = {
      engine: 'leaflet',
      preferCanvas: true,
      tileUrl: ISRAEL_HIKING_TILE_URL,
      setView: vi.fn(),
      setZoom: vi.fn(),
      fitBounds: vi.fn(),
      getViewport: () => ({
        center: ISRAEL_DEFAULT_CENTER,
        zoom: 13,
        bounds: { south: 32.5, west: 34.9, north: 32.7, east: 35.1 },
      }),
      setMarkers: vi.fn(),
      setPolylines: vi.fn((lines) => {
        lastPolylines = lines;
      }),
      invalidateSize: vi.fn(),
      destroy: vi.fn(),
    };

    TestBed.configureTestingModule({
      imports: [OtMapComponent],
      providers: [
        {
          provide: OT_LEAFLET_FACTORY,
          useValue: (
            _el: HTMLElement,
            options: OtMapInitOptions,
            callbacks: OtMapAdapterCallbacks,
          ) => {
            capturedOptions = options;
            capturedCallbacks = callbacks;
            return mockAdapter;
          },
        },
      ],
    });

    const fixture = TestBed.createComponent(OtMapComponent);
    const polylines: readonly OtMapPolyline[] = [
      {
        id: 'ext-1',
        source: 'external',
        points: [
          { lat: 32.6, lng: 35.0 },
          { lat: 32.61, lng: 35.01 },
        ],
      },
      {
        id: 'net-2',
        source: 'network',
        displayLevel: 2,
        points: [
          { lat: 32.61, lng: 35.01 },
          { lat: 32.62, lng: 35.02 },
        ],
      },
    ];
    const edges: readonly OtMapEdge[] = [
      {
        edgeId: 101,
        displayLevel: 3,
        points: [
          { lat: 32.62, lng: 35.02 },
          { lat: 32.63, lng: 35.03 },
        ],
      },
    ];

    fixture.componentRef.setInput('polylines', polylines);
    fixture.componentRef.setInput('edges', edges);
    fixture.componentRef.setInput('interactionMode', 'rate');
    fixture.detectChanges();

    expect(capturedOptions).not.toBeNull();
    expect(capturedOptions!.preferCanvas).toBe(true);
    expect(capturedOptions!.tileUrl).toBe(ISRAEL_HIKING_TILE_URL);

    expect(lastPolylines).toHaveLength(3);
    expect(lastPolylines[0].color).toBe(EXTERNAL_CONNECTOR_STYLE.color);
    expect(lastPolylines[0].dashArray).toBe(EXTERNAL_CONNECTOR_STYLE.dashArray);
    expect(lastPolylines[1].color).toBe(difficultyColor(2));
    expect(lastPolylines[2].color).toBe(difficultyColor(3));
    expect(lastPolylines[2].edgeId).toBe(101);

    const selectedEdges: OtMapEdgeClickEvent[] = [];
    fixture.componentInstance.edgeSelect.subscribe((ev) => selectedEdges.push(ev));
    capturedCallbacks!.onEdgeClick(101, { lat: 32.62, lng: 35.02 });
    expect(selectedEdges).toHaveLength(1);
    expect(selectedEdges[0].edge.edgeId).toBe(101);

    fixture.destroy();
    expect(mockAdapter.destroy).toHaveBeenCalledOnce();
  });

  it('toggles Plan Route vs Rate Trails modes, shows zoom-in hint below networkLayerMinZoom, and gates edgeSelect to rate mode', () => {
    TestBed.configureTestingModule({ imports: [OtMapComponent] });
    const fixture = TestBed.createComponent(OtMapComponent);
    fixture.componentRef.setInput('showModeToggle', true);
    fixture.componentRef.setInput('networkLayerMinZoom', 12);
    fixture.componentRef.setInput('zoom', 10);
    fixture.componentRef.setInput('interactionMode', 'plan');
    fixture.componentRef.setInput('edges', [
      {
        edgeId: 55,
        displayLevel: 1,
        points: [
          { lat: 32.6, lng: 35.0 },
          { lat: 32.61, lng: 35.01 },
        ],
      },
    ]);
    fixture.detectChanges();

    const modeEvents: MapInteractionMode[] = [];
    const edgeEvents: OtMapEdgeClickEvent[] = [];
    fixture.componentInstance.interactionModeChange.subscribe((m) => modeEvents.push(m));
    fixture.componentInstance.edgeSelect.subscribe((e) => edgeEvents.push(e));

    // In 'plan' mode: zoom-in hint hidden and edge selection ignored
    expect(fixture.nativeElement.querySelector('.ot-map-zoom-hint')).toBeNull();
    fixture.componentInstance.selectEdge(55);
    expect(edgeEvents).toHaveLength(0);

    // Click Rate Trails toggle button
    const buttons = fixture.nativeElement.querySelectorAll(
      '.ot-map-mode-btn',
    ) as NodeListOf<HTMLButtonElement>;
    buttons[1].click();
    expect(modeEvents).toEqual(['rate']);

    // Switch input to 'rate' mode at zoom 10 (< 12) -> zoom-in hint visible & edgeSelect active
    fixture.componentRef.setInput('interactionMode', 'rate');
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('.ot-map-zoom-hint')).not.toBeNull();

    fixture.componentInstance.selectEdge(55);
    expect(edgeEvents).toHaveLength(1);

    // Zoom in to 13 (>= 12) -> zoom-in hint hides
    fixture.componentInstance.setZoom(13);
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('.ot-map-zoom-hint')).toBeNull();
  });

  it('avoids viewport feedback loops and preserves panned center when only zoom input changes', () => {
    TestBed.configureTestingModule({ imports: [OtMapComponent] });
    const fixture = TestBed.createComponent(OtMapComponent);
    fixture.detectChanges();

    const component = fixture.componentInstance;
    const viewportEvents: number[] = [];
    component.viewportChange.subscribe((vp) => {
      viewportEvents.push(vp.zoom);
      // Mirror a two-way bound consumer writing viewport back into [center]/[zoom]
      fixture.componentRef.setInput('center', vp.center);
      fixture.componentRef.setInput('zoom', vp.zoom);
    });

    // User pans to a new coordinate
    const pannedCenter = { lat: 32.8, lng: 35.15 };
    component.setView(pannedCenter, 14);
    fixture.detectChanges();

    expect(viewportEvents).toEqual([14]);
    expect(component.getViewport()?.center.lat).toBeCloseTo(32.8, 5);
    expect(component.getViewport()?.center.lng).toBeCloseTo(35.15, 5);

    // Calling setView with identical center & zoom is a no-op (no extra viewportChange emission)
    component.setView({ lat: 32.8, lng: 35.15 }, 14);
    expect(viewportEvents).toEqual([14]);

    // Pan without syncing [center] input, then update [zoom] input -> must NOT snap back to stale center!
    const fixture2 = TestBed.createComponent(OtMapComponent);
    fixture2.detectChanges();
    fixture2.componentInstance.setView({ lat: 31.2, lng: 34.8 });
    fixture2.componentRef.setInput('zoom', 15);
    fixture2.detectChanges();

    expect(fixture2.componentInstance.getViewport()?.zoom).toBe(15);
    expect(fixture2.componentInstance.getViewport()?.center.lat).toBeCloseTo(31.2, 5);
    expect(fixture2.componentInstance.getViewport()?.center.lng).toBeCloseTo(34.8, 5);
  });
});
