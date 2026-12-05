import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  computed,
  inject,
  signal,
  viewChild,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { finalize } from 'rxjs';
import type { CoordinateSchema } from '../../api-client';
import {
  ApiErrorService,
  I18nService,
  LoadingOverlayService,
  OtDirDirective,
  OtTranslatePipe,
  type NormalizedApiError,
  type TranslationParams,
} from '../../core';
import { DEFAULT_MAP_ZOOM, ISRAEL_DEFAULT_CENTER, MAX_MAP_ZOOM, MIN_MAP_ZOOM } from '../../shared/contracts';
import {
  OtMapComponent,
  type OtMapMarker,
  type OtMapPolyline,
  type OtMapViewport,
} from '../../shared/map';
import { OtDifficultyLegendComponent } from '../../shared/ui';
import { registerAdminI18nScope, resolveAdminErrorKey } from './admin-i18n';
import {
  AdminNetworkCacheService,
  computeBoundsForCoordinates,
  edgesGeoJsonToPolylines,
  findNearestAdminNode,
  nodesGeoJsonToAdminNodes,
  type AdminMapNode,
} from './admin-network-cache.service';

interface LoadStatusMeta {
  readonly count: number;
  readonly revision: number;
  readonly fromCache: boolean;
}

@Component({
  selector: 'ot-admin-repository-map-page',
  standalone: true,
  imports: [OtDirDirective, OtTranslatePipe, OtMapComponent, OtDifficultyLegendComponent],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <section class="ot-admin-map" otDir data-testid="admin-repository-map-page">
      <header class="ot-admin-map__header">
        <div>
          <h2 class="ot-admin-map__title">{{ 'admin.map.title' | otTranslate }}</h2>
          <p class="ot-admin-map__desc">{{ 'admin.map.description' | otTranslate }}</p>
        </div>

        <div class="ot-admin-map__actions">
          <button
            type="button"
            class="ot-btn ot-btn-primary"
            [disabled]="loadingEdges()"
            data-testid="load-all-tracks-btn"
            (click)="loadAllTracks()"
          >
            {{ 'admin.map.actions.loadAllTracks' | otTranslate }}
          </button>

          <button
            type="button"
            class="ot-btn"
            [disabled]="loadingNodes()"
            data-testid="load-all-points-btn"
            (click)="loadAllPoints()"
          >
            {{ 'admin.map.actions.loadAllPoints' | otTranslate }}
          </button>
        </div>
      </header>

      <p class="ot-admin-map__hint">{{ 'admin.map.hint' | otTranslate }}</p>

      @if (error(); as err) {
        <div class="ot-alert ot-alert--error" role="alert" data-testid="admin-map-error">
          {{ errorKey(err) | otTranslate: errorParams(err) }}
        </div>
      }

      @if (edgesStatus() || nodesStatus()) {
        <div class="ot-admin-map__stats" role="status" data-testid="admin-map-stats">
          @if (edgesStatus(); as es) {
            <span class="ot-stat-chip" data-testid="edges-status-chip">
              @if (es.count === 0) {
                {{ 'admin.map.stats.emptyEdges' | otTranslate }}
              } @else {
                {{
                  'admin.map.stats.edgesLoaded'
                    | otTranslate: { count: es.count, revision: es.revision }
                }}
              }
              <span class="ot-stat-chip__cache" data-testid="edges-cache-indicator">
                @if (es.fromCache) {
                  {{ 'admin.map.stats.cacheRevalidated' | otTranslate }}
                } @else {
                  {{ 'admin.map.stats.freshData' | otTranslate }}
                }
              </span>
            </span>
          }

          @if (nodesStatus(); as ns) {
            <span class="ot-stat-chip" data-testid="nodes-status-chip">
              @if (ns.count === 0) {
                {{ 'admin.map.stats.emptyNodes' | otTranslate }}
              } @else {
                {{
                  'admin.map.stats.nodesLoaded'
                    | otTranslate: { count: ns.count, revision: ns.revision }
                }}
              }
              <span class="ot-stat-chip__cache" data-testid="nodes-cache-indicator">
                @if (ns.fromCache) {
                  {{ 'admin.map.stats.cacheRevalidated' | otTranslate }}
                } @else {
                  {{ 'admin.map.stats.freshData' | otTranslate }}
                }
              </span>
            </span>
          }
        </div>
      }

      <div class="ot-admin-map__stage">
        <ot-map
          #mapRef
          [center]="defaultCenter"
          [zoom]="defaultZoom"
          [minZoom]="minZoom"
          [maxZoom]="maxZoom"
          [preferCanvas]="true"
          [showModeToggle]="false"
          [markers]="nodeMarkers()"
          [polylines]="edgePolylines()"
          (mapClick)="onMapClick($event)"
          (zoomChange)="onZoomChange($event)"
          (viewportChange)="onViewportChange($event)"
        />

        @if (selectedNode(); as node) {
          <aside
            class="ot-node-popup"
            role="region"
            [attr.aria-label]="'admin.map.popup.regionLabel' | otTranslate"
            data-testid="node-coordinate-popup"
          >
            <div class="ot-node-popup__header">
              <strong class="ot-node-popup__title">
                {{ 'admin.map.popup.title' | otTranslate: { nodeId: node.nodeId } }}
              </strong>
              <button
                type="button"
                class="ot-node-popup__close"
                [attr.aria-label]="'admin.map.actions.closePopup' | otTranslate"
                data-testid="close-node-popup-btn"
                (click)="closeNodePopup()"
              >
                {{ 'shared.dialog.close' | otTranslate }}
              </button>
            </div>

            <dl class="ot-node-popup__list">
              <div class="ot-node-popup__row">
                <dt>{{ 'admin.map.popup.latitude' | otTranslate }}</dt>
                <dd data-testid="node-popup-lat"><bdi>{{ formatCoord(node.lat) }}</bdi></dd>
              </div>
              <div class="ot-node-popup__row">
                <dt>{{ 'admin.map.popup.longitude' | otTranslate }}</dt>
                <dd data-testid="node-popup-lng"><bdi>{{ formatCoord(node.lng) }}</bdi></dd>
              </div>
              @if (node.ele !== null) {
                <div class="ot-node-popup__row">
                  <dt>{{ 'admin.map.popup.elevation' | otTranslate }}</dt>
                  <dd data-testid="node-popup-ele">
                    <bdi>{{ 'admin.map.popup.elevationUnit' | otTranslate: { value: formatElevation(node.ele) } }}</bdi>
                  </dd>
                </div>
              }
            </dl>
          </aside>
        }
      </div>

      <ot-difficulty-legend [showExternalConnectorNote]="false" />
    </section>
  `,
  styles: [
    `
      .ot-admin-map {
        display: flex;
        flex-direction: column;
        gap: var(--ot-space-3, 0.75rem);
        text-align: start;
      }

      .ot-admin-map__header {
        display: flex;
        flex-wrap: wrap;
        align-items: flex-start;
        justify-content: space-between;
        gap: var(--ot-space-3, 0.75rem);
      }

      .ot-admin-map__title {
        margin: 0;
        font-size: 1.25rem;
        font-weight: 700;
        color: var(--ot-color-text, #0f172a);
      }

      .ot-admin-map__desc {
        margin-block-start: var(--ot-space-1, 0.25rem);
        margin-block-end: 0;
        font-size: 0.9375rem;
        color: var(--ot-color-text-muted, #475569);
      }

      .ot-admin-map__actions {
        display: flex;
        flex-wrap: wrap;
        gap: var(--ot-space-2, 0.5rem);
      }

      .ot-admin-map__hint {
        margin: 0;
        font-size: 0.875rem;
        color: var(--ot-color-text-muted, #475569);
      }

      .ot-admin-map__stats {
        display: flex;
        flex-wrap: wrap;
        gap: var(--ot-space-2, 0.5rem);
      }

      .ot-stat-chip {
        display: inline-flex;
        flex-wrap: wrap;
        align-items: center;
        gap: var(--ot-space-2, 0.5rem);
        padding-block: var(--ot-space-1, 0.25rem);
        padding-inline: var(--ot-space-3, 0.75rem);
        border-radius: var(--ot-radius-sm, 0.375rem);
        background-color: var(--ot-color-surface-subtle, #f1f5f9);
        border: 1px solid var(--ot-color-border, #cbd5e1);
        font-size: 0.875rem;
      }

      .ot-stat-chip__cache {
        font-size: 0.75rem;
        font-weight: 600;
        color: var(--ot-color-primary, #1b5e20);
      }

      .ot-admin-map__stage {
        position: relative;
        block-size: 28rem;
        inline-size: 100%;
      }

      .ot-node-popup {
        position: absolute;
        inset-block-start: var(--ot-space-3, 0.75rem);
        inset-inline-end: var(--ot-space-3, 0.75rem);
        z-index: 500;
        inline-size: min(20rem, calc(100% - 1.5rem));
        padding-block: var(--ot-space-3, 0.75rem);
        padding-inline: var(--ot-space-4, 1rem);
        border-radius: var(--ot-radius-md, 0.5rem);
        background-color: var(--ot-color-surface, #ffffff);
        border: 1px solid var(--ot-color-border, #cbd5e1);
        box-shadow: 0 8px 24px rgba(15, 23, 42, 0.16);
        box-sizing: border-box;
      }

      .ot-node-popup__header {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: var(--ot-space-2, 0.5rem);
        margin-block-end: var(--ot-space-2, 0.5rem);
      }

      .ot-node-popup__title {
        font-size: 0.9375rem;
        color: var(--ot-color-text, #0f172a);
      }

      .ot-node-popup__close {
        min-block-size: 2rem;
        padding-block: var(--ot-space-1, 0.25rem);
        padding-inline: var(--ot-space-2, 0.5rem);
        border-radius: var(--ot-radius-sm, 0.375rem);
        border: 1px solid var(--ot-color-border, #cbd5e1);
        background-color: var(--ot-color-surface-subtle, #f1f5f9);
        color: var(--ot-color-text, #0f172a);
        font-size: 0.8125rem;
        cursor: pointer;
      }

      .ot-node-popup__list {
        margin: 0;
        display: flex;
        flex-direction: column;
        gap: var(--ot-space-1, 0.25rem);
      }

      .ot-node-popup__row {
        display: flex;
        justify-content: space-between;
        gap: var(--ot-space-2, 0.5rem);
        font-size: 0.875rem;
      }

      .ot-node-popup__row dt {
        color: var(--ot-color-text-muted, #475569);
      }

      .ot-node-popup__row dd {
        margin: 0;
        font-weight: 600;
        color: var(--ot-color-text, #0f172a);
      }

      .ot-alert--error {
        padding-block: var(--ot-space-3, 0.75rem);
        padding-inline: var(--ot-space-4, 1rem);
        border-radius: var(--ot-radius-sm, 0.375rem);
        background-color: #fef2f2;
        border: 1px solid #fca5a5;
        color: var(--ot-color-danger, #b91c1c);
      }
    `,
  ],
})
export class AdminRepositoryMapPageComponent {
  private readonly cache = inject(AdminNetworkCacheService);
  private readonly loadingOverlay = inject(LoadingOverlayService);
  private readonly apiError = inject(ApiErrorService);
  private readonly i18n = inject(I18nService);
  private readonly destroyRef = inject(DestroyRef);

  private readonly mapRef = viewChild<OtMapComponent>('mapRef');

  readonly defaultCenter = ISRAEL_DEFAULT_CENTER;
  readonly defaultZoom = DEFAULT_MAP_ZOOM;
  readonly minZoom = MIN_MAP_ZOOM;
  readonly maxZoom = MAX_MAP_ZOOM;

  readonly loadingEdges = signal<boolean>(false);
  readonly loadingNodes = signal<boolean>(false);
  readonly edgePolylines = signal<readonly OtMapPolyline[]>([]);
  readonly loadedNodes = signal<readonly AdminMapNode[]>([]);
  readonly selectedNode = signal<AdminMapNode | null>(null);
  readonly edgesStatus = signal<LoadStatusMeta | null>(null);
  readonly nodesStatus = signal<LoadStatusMeta | null>(null);
  readonly error = signal<NormalizedApiError | null>(null);
  readonly currentZoom = signal<number>(DEFAULT_MAP_ZOOM);

  readonly nodeMarkers = computed<readonly OtMapMarker[]>(() =>
    this.loadedNodes().map((node) => node.marker),
  );

  constructor() {
    registerAdminI18nScope(this.i18n);
  }

  loadAllTracks(): void {
    if (this.loadingEdges()) {
      return;
    }
    this.error.set(null);
    this.loadingEdges.set(true);

    // AC-39 & AC-49: Load all tracks MUST show the global loading overlay.
    this.loadingOverlay
      .track(this.cache.loadAllEdges())
      .pipe(
        takeUntilDestroyed(this.destroyRef),
        finalize(() => this.loadingEdges.set(false)),
      )
      .subscribe({
        next: (result) => {
          const polylines = edgesGeoJsonToPolylines(result.data);
          this.edgePolylines.set(polylines);
          this.edgesStatus.set({
            count: polylines.length,
            revision: result.data.graph_revision,
            fromCache: result.fromCache,
          });
          const allPoints = polylines.flatMap((line) => line.points);
          const bounds = computeBoundsForCoordinates(allPoints);
          if (bounds) {
            this.mapRef()?.fitBounds(bounds);
          }
        },
        error: (err: unknown) => {
          const normalized = this.apiError.getNormalizedError(err);
          if (normalized.status === 401 || normalized.status === 403) {
            this.clearLoadedLayers();
          }
          this.error.set(normalized);
        },
      });
  }

  loadAllPoints(): void {
    if (this.loadingNodes()) {
      return;
    }
    this.error.set(null);
    this.loadingNodes.set(true);

    // AC-40 & AC-49: Load all points MUST show the global loading overlay.
    this.loadingOverlay
      .track(this.cache.loadAllNodes())
      .pipe(
        takeUntilDestroyed(this.destroyRef),
        finalize(() => this.loadingNodes.set(false)),
      )
      .subscribe({
        next: (result) => {
          const nodes = nodesGeoJsonToAdminNodes(result.data);
          this.loadedNodes.set(nodes);
          this.nodesStatus.set({
            count: nodes.length,
            revision: result.data.graph_revision,
            fromCache: result.fromCache,
          });

          const currentSelected = this.selectedNode();
          if (currentSelected) {
            const refreshed = nodes.find((n) => n.nodeId === currentSelected.nodeId) ?? null;
            this.selectedNode.set(refreshed);
          }

          const bounds = computeBoundsForCoordinates(nodes.map((n) => n.marker.position));
          if (bounds) {
            this.mapRef()?.fitBounds(bounds);
          }
        },
        error: (err: unknown) => {
          const normalized = this.apiError.getNormalizedError(err);
          if (normalized.status === 401 || normalized.status === 403) {
            this.clearLoadedLayers();
          }
          this.error.set(normalized);
        },
      });
  }

  onMapClick(position: CoordinateSchema): void {
    const nodes = this.loadedNodes();
    if (nodes.length === 0) {
      return;
    }
    const zoom = this.mapRef()?.getViewport()?.zoom ?? this.currentZoom();
    const matched = findNearestAdminNode(position, nodes, zoom);
    this.selectedNode.set(matched);
  }

  onZoomChange(zoom: number): void {
    this.currentZoom.set(zoom);
  }

  onViewportChange(viewport: OtMapViewport): void {
    this.currentZoom.set(viewport.zoom);
  }

  closeNodePopup(): void {
    this.selectedNode.set(null);
  }

  private clearLoadedLayers(): void {
    this.edgePolylines.set([]);
    this.loadedNodes.set([]);
    this.selectedNode.set(null);
    this.edgesStatus.set(null);
    this.nodesStatus.set(null);
  }

  formatCoord(value: number): string {
    return value.toFixed(6);
  }

  formatElevation(value: number): string {
    return Number.isInteger(value) ? String(value) : value.toFixed(1);
  }

  errorKey(err: NormalizedApiError): string {
    return resolveAdminErrorKey(this.i18n, err);
  }

  errorParams(err: NormalizedApiError): TranslationParams | undefined {
    if (err.retryAfterSeconds !== null) {
      return { seconds: err.retryAfterSeconds };
    }
    return undefined;
  }
}
