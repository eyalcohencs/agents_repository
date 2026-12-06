import {
  AfterViewInit,
  ChangeDetectionStrategy,
  Component,
  ElementRef,
  OnDestroy,
  computed,
  effect,
  inject,
  input,
  output,
  signal,
  viewChild,
} from '@angular/core';
import type { CoordinateSchema } from '../../api-client';
import { OtTranslatePipe } from '../../core/i18n';
import {
  EXTERNAL_CONNECTOR_STYLE,
  ISRAEL_DEFAULT_CENTER,
  MAP_ZOOM_BOUNDS,
  difficultyColor,
  type MapInteractionMode,
} from '../contracts';
import { createHeadlessMapAdapter } from './headless-map.adapter';
import {
  ISRAEL_HIKING_TILE_URL,
  OT_LEAFLET_FACTORY,
  type OtMapAdapter,
  type OtMapBounds,
  type OtMapEdge,
  type OtMapEdgeClickEvent,
  type OtMapMarker,
  type OtMapPolyline,
  type OtMapRenderPolyline,
  type OtMapViewport,
} from './map.models';

@Component({
  selector: 'ot-map',
  standalone: true,
  imports: [OtTranslatePipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <div class="ot-map-wrapper" [attr.data-mode]="interactionMode()">
      @if (showModeToggle()) {
        <div
          class="ot-map-mode-bar"
          role="group"
          [attr.aria-label]="'shared.map.modeLabel' | otTranslate"
        >
          <button
            type="button"
            class="ot-map-mode-btn"
            [class.ot-map-mode-btn--active]="interactionMode() === 'plan'"
            [attr.aria-pressed]="interactionMode() === 'plan'"
            (click)="setInteractionMode('plan')"
          >
            {{ 'shared.map.modePlan' | otTranslate }}
          </button>
          <button
            type="button"
            class="ot-map-mode-btn"
            [class.ot-map-mode-btn--active]="interactionMode() === 'rate'"
            [attr.aria-pressed]="interactionMode() === 'rate'"
            (click)="setInteractionMode('rate')"
          >
            {{ 'shared.map.modeRate' | otTranslate }}
          </button>
        </div>
      }

      @if (showZoomInHint()) {
        <div class="ot-map-zoom-hint" role="status" aria-live="polite">
          {{ 'shared.map.zoomInHint' | otTranslate: { minZoom: networkLayerMinZoom() } }}
        </div>
      }

      <div
        #mapHost
        class="ot-map-canvas"
        role="region"
        [attr.aria-label]="'shared.map.canvasRegionLabel' | otTranslate"
      ></div>
    </div>
  `,
  styles: [
    `
      :host {
        display: block;
        inline-size: 100%;
        block-size: 100%;
        min-block-size: 18rem;
      }

      .ot-map-wrapper {
        position: relative;
        z-index: 0;
        isolation: isolate;
        inline-size: 100%;
        block-size: 100%;
        min-block-size: 18rem;
        border-radius: var(--ot-radius-md, 0.5rem);
        overflow: hidden;
        border: 1px solid var(--ot-color-border, #cbd5e1);
        background-color: #e2e8f0;
      }

      .ot-map-canvas {
        inline-size: 100%;
        block-size: 100%;
        min-block-size: 18rem;
        touch-action: manipulation;
      }

      .ot-map-mode-bar {
        position: absolute;
        inset-block-start: 0.75rem;
        inset-inline-start: 0.75rem;
        z-index: 1000;
        display: inline-flex;
        border-radius: var(--ot-radius-sm, 0.375rem);
        background-color: var(--ot-color-surface, #ffffff);
        border: 1px solid var(--ot-color-border, #cbd5e1);
        overflow: hidden;
      }

      .ot-map-mode-btn {
        min-block-size: 2.5rem;
        padding-block: 0.375rem;
        padding-inline: 0.875rem;
        border: 0;
        background: transparent;
        color: var(--ot-color-text, #0f172a);
        font-size: 0.875rem;
        font-weight: 500;
        cursor: pointer;
      }

      .ot-map-mode-btn.ot-map-mode-btn--active {
        background-color: var(--ot-color-primary, #1b5e20);
        color: #ffffff;
      }

      .ot-map-zoom-hint {
        position: absolute;
        inset-block-end: 0.75rem;
        inset-inline-start: 0.75rem;
        inset-inline-end: 0.75rem;
        z-index: 1000;
        max-inline-size: 28rem;
        padding-block: 0.5rem;
        padding-inline: 0.75rem;
        border-radius: var(--ot-radius-sm, 0.375rem);
        background-color: rgba(15, 23, 42, 0.88);
        color: #ffffff;
        font-size: 0.875rem;
        text-align: start;
      }
    `,
  ],
})
export class OtMapComponent implements AfterViewInit, OnDestroy {
  private readonly adapterFactory =
    inject(OT_LEAFLET_FACTORY, { optional: true }) ?? createHeadlessMapAdapter;

  private readonly mapHost = viewChild.required<ElementRef<HTMLElement>>('mapHost');

  readonly center = input<CoordinateSchema>(ISRAEL_DEFAULT_CENTER);
  readonly zoom = input<number>(MAP_ZOOM_BOUNDS.defaultZoom);
  readonly minZoom = input<number>(MAP_ZOOM_BOUNDS.min);
  readonly maxZoom = input<number>(MAP_ZOOM_BOUNDS.max);
  readonly tileUrl = input<string>(ISRAEL_HIKING_TILE_URL);
  readonly preferCanvas = input<boolean>(true);
  readonly interactionMode = input<MapInteractionMode>('plan');
  readonly showModeToggle = input<boolean>(false);
  readonly networkLayerMinZoom = input<number>(12);
  readonly markers = input<readonly OtMapMarker[]>([]);
  readonly polylines = input<readonly OtMapPolyline[]>([]);
  readonly edges = input<readonly OtMapEdge[]>([]);

  readonly interactionModeChange = output<MapInteractionMode>();
  readonly viewportChange = output<OtMapViewport>();
  readonly zoomChange = output<number>();
  readonly mapClick = output<CoordinateSchema>();
  readonly edgeSelect = output<OtMapEdgeClickEvent>();

  private adapter: OtMapAdapter | null = null;
  private readonly currentZoomSignal = signal<number>(MAP_ZOOM_BOUNDS.defaultZoom);
  private readonly currentViewportSignal = signal<OtMapViewport | null>(null);

  readonly currentZoom = this.currentZoomSignal.asReadonly();
  readonly renderedPolylines = computed<readonly OtMapRenderPolyline[]>(() => {
    const customLines: OtMapRenderPolyline[] = this.polylines().map((line) => {
      if (line.source === 'external') {
        return {
          id: line.id,
          points: line.points,
          color: line.color ?? EXTERNAL_CONNECTOR_STYLE.color,
          weight: line.weight ?? EXTERNAL_CONNECTOR_STYLE.weight,
          opacity: line.opacity ?? EXTERNAL_CONNECTOR_STYLE.opacity,
          dashArray: line.dashArray ?? EXTERNAL_CONNECTOR_STYLE.dashArray,
        };
      }
      return {
        id: line.id,
        points: line.points,
        color: line.color ?? difficultyColor(line.displayLevel ?? 1),
        weight: line.weight ?? 5,
        opacity: line.opacity ?? 0.95,
        dashArray: line.dashArray,
      };
    });

    const edgeLines: OtMapRenderPolyline[] = this.edges().map((edge) => ({
      id: `edge-${edge.edgeId}`,
      points: edge.points,
      color: difficultyColor(edge.displayLevel),
      weight: edge.selected ? 7 : 5,
      opacity: edge.selected ? 1 : 0.9,
      edgeId: edge.edgeId,
      selected: edge.selected,
    }));

    return [...customLines, ...edgeLines];
  });

  readonly showZoomInHint = computed<boolean>(
    () => this.interactionMode() === 'rate' && this.currentZoomSignal() < this.networkLayerMinZoom(),
  );

  constructor() {
    effect(() => {
      const markers = this.markers();
      this.adapter?.setMarkers(markers);
    });

    effect(() => {
      const lines = this.renderedPolylines();
      this.adapter?.setPolylines(lines);
    });

    effect(() => {
      const targetCenter = this.center();
      if (!this.adapter) {
        return;
      }
      const current = this.adapter.getViewport().center;
      if (
        current.lat === targetCenter.lat &&
        current.lng === targetCenter.lng &&
        current.ele === targetCenter.ele
      ) {
        return;
      }
      this.adapter.setView(targetCenter);
    });

    effect(() => {
      const targetZoom = this.clampZoom(this.zoom());
      if (!this.adapter) {
        this.currentZoomSignal.set(targetZoom);
        return;
      }
      if (this.adapter.getViewport().zoom === targetZoom) {
        return;
      }
      this.adapter.setZoom(targetZoom);
    });
  }

  ngAfterViewInit(): void {
    const initialZoom = this.clampZoom(this.zoom());
    this.currentZoomSignal.set(initialZoom);

    this.adapter = this.adapterFactory(
      this.mapHost().nativeElement,
      {
        center: this.center(),
        zoom: initialZoom,
        minZoom: this.minZoom(),
        maxZoom: this.maxZoom(),
        tileUrl: this.tileUrl(),
        preferCanvas: this.preferCanvas(),
        externalConnectorStyle: EXTERNAL_CONNECTOR_STYLE,
      },
      {
        onViewportChange: (viewport) => {
          const prevZoom = this.currentZoomSignal();
          this.currentZoomSignal.set(viewport.zoom);
          this.currentViewportSignal.set(viewport);
          this.viewportChange.emit(viewport);
          if (viewport.zoom !== prevZoom) {
            this.zoomChange.emit(viewport.zoom);
          }
        },
        onMapClick: (position) => {
          this.mapClick.emit(position);
        },
        onEdgeClick: (edgeId, position) => {
          this.emitEdgeSelect(edgeId, position);
        },
      },
    );

    this.adapter.setMarkers(this.markers());
    this.adapter.setPolylines(this.renderedPolylines());
    this.currentViewportSignal.set(this.adapter.getViewport());
  }

  ngOnDestroy(): void {
    this.adapter?.destroy();
    this.adapter = null;
  }

  setInteractionMode(mode: MapInteractionMode): void {
    if (mode !== this.interactionMode()) {
      this.interactionModeChange.emit(mode);
    }
  }

  setView(center: CoordinateSchema, zoom?: number): void {
    const clampedZoom = zoom !== undefined ? this.clampZoom(zoom) : undefined;
    this.adapter?.setView(center, clampedZoom);
  }

  setZoom(zoom: number): void {
    this.adapter?.setZoom(this.clampZoom(zoom));
  }

  fitBounds(bounds: OtMapBounds): void {
    this.adapter?.fitBounds(bounds);
  }

  getViewport(): OtMapViewport | null {
    return this.adapter?.getViewport() ?? this.currentViewportSignal();
  }

  selectEdge(edgeId: number, position?: CoordinateSchema): void {
    const edge = this.edges().find((item) => item.edgeId === edgeId);
    if (!edge) {
      return;
    }
    const clickPos = position ?? edge.points[0] ?? this.center();
    this.emitEdgeSelect(edgeId, clickPos);
  }

  private emitEdgeSelect(edgeId: number, position: CoordinateSchema): void {
    if (this.interactionMode() !== 'rate') {
      return;
    }
    const edge = this.edges().find((item) => item.edgeId === edgeId);
    if (edge) {
      this.edgeSelect.emit({ edge, position });
    }
  }

  private clampZoom(zoom: number): number {
    return Math.min(Math.max(zoom, this.minZoom()), this.maxZoom());
  }
}
