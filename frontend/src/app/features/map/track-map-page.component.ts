import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  InjectionToken,
  NgZone,
  OnInit,
  computed,
  inject,
  signal,
  viewChild,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { RouterLink } from '@angular/router';
import { EMPTY, Subject, catchError, finalize, switchMap, tap } from 'rxjs';
import {
  OnTrackApiClient,
  type CoordinateSchema,
  type DifficultyLevel,
  type EntitlementResponse,
  type LocationSearchResultSchema,
  type NetworkEdgeSchema,
  type RouteSegmentSchema,
} from '../../api-client';
import { ApiErrorService, I18nService, OtDirDirective, OtTranslatePipe } from '../../core';
import {
  DEFAULT_MAP_ZOOM,
  ISRAEL_DEFAULT_CENTER,
  MAX_MAP_ZOOM,
  MIN_MAP_ZOOM,
  difficultyToDisplayLevel,
  type EdgeRatingSubmittedEvent,
  type MapInteractionMode,
  type MapSearchSelectionEvent,
} from '../../shared/contracts';
import {
  OtMapComponent,
  type OtMapEdge,
  type OtMapEdgeClickEvent,
  type OtMapMarker,
  type OtMapPolyline,
  type OtMapViewport,
} from '../../shared/map';
import { OtComingSoonComponent, OtDifficultyLegendComponent } from '../../shared/ui';
import {
  mergeRatableEdges,
  resolveEdgeClick,
  type NearbyEdgeMatch,
  type RatableEdgeCandidate,
} from './edge-disambiguation';
import { EdgeDisambiguationDialogComponent } from './edge-disambiguation-dialog.component';
import { EdgeRatingDialogComponent } from './edge-rating-dialog.component';
import { downloadRouteGpx, hasValidRoutePoints } from './gpx-exporter';
import { registerMapI18nScope } from './map-i18n';
import { MapSearchBarComponent } from './map-search-bar.component';
import { RouteRequestService } from './route-request.service';

export const DEFAULT_NETWORK_LAYER_MIN_ZOOM = 12;
const SEARCH_FOCUS_MIN_ZOOM = 14;
const FALLBACK_ERROR_I18N_KEY = 'shared.errors.INTERNAL_ERROR';

export interface GeolocationProvider {
  getCurrentPosition(
    successCallback: PositionCallback,
    errorCallback?: PositionErrorCallback | null,
    options?: PositionOptions,
  ): void;
}

export const OT_GEOLOCATION = new InjectionToken<GeolocationProvider | null>('OT_GEOLOCATION', {
  providedIn: 'root',
  factory: () =>
    typeof navigator !== 'undefined' && navigator.geolocation ? navigator.geolocation : null,
});

interface ViewportErrorState {
  readonly i18nKey: string;
  readonly retryAfterSeconds: number | null;
}

function formatCoordinate3(value: number | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    return '';
  }
  return value.toFixed(3);
}

function resolveSegmentDisplayLevel(segment: RouteSegmentSchema): DifficultyLevel {
  if (
    segment.display_level === 1 ||
    segment.display_level === 2 ||
    segment.display_level === 3
  ) {
    return segment.display_level;
  }
  if (
    typeof segment.avg_difficulty === 'number' &&
    Number.isFinite(segment.avg_difficulty) &&
    segment.avg_difficulty >= 1 &&
    segment.avg_difficulty <= 3
  ) {
    return difficultyToDisplayLevel(segment.avg_difficulty);
  }
  return 1;
}

@Component({
  selector: 'ot-track-map-page',
  standalone: true,
  imports: [
    RouterLink,
    OtDirDirective,
    OtTranslatePipe,
    OtMapComponent,
    OtDifficultyLegendComponent,
    OtComingSoonComponent,
    MapSearchBarComponent,
    EdgeRatingDialogComponent,
    EdgeDisambiguationDialogComponent,
  ],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <div class="ot-map-page" otDir data-testid="track-map-page">
      <aside
        class="ot-map-panel"
        [attr.aria-label]="'map.page.controlPanelLabel' | otTranslate"
      >
        <header class="ot-map-panel__header">
          <h1 class="ot-map-panel__title">{{ 'map.page.title' | otTranslate }}</h1>
          <p class="ot-map-panel__hint">
            @if (interactionMode() === 'plan') {
              {{ 'map.page.modeHintPlan' | otTranslate }}
            } @else {
              {{ 'map.page.modeHintRate' | otTranslate }}
            }
          </p>
        </header>

        <ot-map-search-bar
          #searchBar
          (locationAction)="onSearchAction($event)"
          (cleared)="onSearchCleared()"
        />

        @if (entitlement(); as ent) {
          @if (!ent.allowed) {
            <section
              class="ot-banner ot-banner--lock"
              role="status"
              data-testid="entitlement-lock-banner"
            >
              <strong class="ot-banner__title">
                {{ 'map.entitlement.lockedTitle' | otTranslate }}
              </strong>
              <p class="ot-banner__text">
                {{
                  'map.entitlement.lockedDescription'
                    | otTranslate: { required: ent.min_required_tracks, current: ent.qualifying_count }
                }}
              </p>
              @if (remainingRequiredTracks() > 0) {
                <p class="ot-banner__text">
                  {{
                    'map.entitlement.remainingNeeded'
                      | otTranslate: { remaining: remainingRequiredTracks() }
                  }}
                </p>
              }
              @if (ent.free_allowance_limit > 0) {
                <p class="ot-banner__text">
                  {{
                    'map.entitlement.freeAllowanceRemaining'
                      | otTranslate: {
                          remaining: ent.free_allowance_remaining,
                          limit: ent.free_allowance_limit
                        }
                  }}
                </p>
              }
              <a
                class="ot-banner__cta"
                data-testid="entitlement-upload-cta"
                routerLink="/my-tracks"
                [queryParams]="{ upload: '1' }"
              >
                {{ 'map.entitlement.uploadCta' | otTranslate }}
              </a>
            </section>
          } @else {
            @if (ent.grace_until) {
              <p class="ot-status-chip" data-testid="entitlement-grace-notice">
                {{ 'map.entitlement.graceActive' | otTranslate: { until: ent.grace_until } }}
              </p>
            } @else if (!ent.contribution_eligible && !ent.admin_exempt && ent.free_allowance_limit > 0) {
              <p class="ot-status-chip" data-testid="entitlement-free-notice">
                {{
                  'map.entitlement.freeAllowanceRemaining'
                    | otTranslate: {
                        remaining: ent.free_allowance_remaining,
                        limit: ent.free_allowance_limit
                      }
                }}
              </p>
            }
          }
        }

        <section class="ot-card" aria-labelledby="ot-coords-heading">
          <h2 id="ot-coords-heading" class="ot-card__title">
            {{ 'map.coordinates.sectionTitle' | otTranslate }}
          </h2>
          <p class="ot-card__step-hint" data-testid="next-step-hint">
            @if (nextRequiredStep() === 'start') {
              {{ 'map.coordinates.selectStartHint' | otTranslate }}
            } @else if (nextRequiredStep() === 'finish') {
              {{ 'map.coordinates.selectFinishHint' | otTranslate }}
            } @else {
              {{ 'map.coordinates.readyHint' | otTranslate }}
            }
          </p>

          <div
            class="ot-coord-group"
            [class.ot-coord-group--active]="nextRequiredStep() === 'start'"
            [attr.aria-current]="nextRequiredStep() === 'start' ? 'step' : null"
            data-testid="start-coord-group"
          >
            <div class="ot-coord-group__label">
              <span class="ot-coord-badge ot-coord-badge--start" aria-hidden="true">A</span>
              <span>{{ 'map.coordinates.startLabel' | otTranslate }}</span>
            </div>
            <div class="ot-coord-group__inputs">
              <label class="ot-coord-field">
                <span>{{ 'map.coordinates.latLabel' | otTranslate }}</span>
                <input
                  type="text"
                  readonly
                  inputmode="none"
                  data-testid="start-lat-input"
                  [value]="startLatDisplay()"
                  [placeholder]="'map.coordinates.startPlaceholder' | otTranslate"
                />
              </label>
              <label class="ot-coord-field">
                <span>{{ 'map.coordinates.lngLabel' | otTranslate }}</span>
                <input
                  type="text"
                  readonly
                  inputmode="none"
                  data-testid="start-lng-input"
                  [value]="startLngDisplay()"
                  [placeholder]="'map.coordinates.startPlaceholder' | otTranslate"
                />
              </label>
            </div>
          </div>

          <div
            class="ot-coord-group"
            [class.ot-coord-group--active]="nextRequiredStep() === 'finish'"
            [attr.aria-current]="nextRequiredStep() === 'finish' ? 'step' : null"
            data-testid="finish-coord-group"
          >
            <div class="ot-coord-group__label">
              <span class="ot-coord-badge ot-coord-badge--finish" aria-hidden="true">B</span>
              <span>{{ 'map.coordinates.finishLabel' | otTranslate }}</span>
            </div>
            <div class="ot-coord-group__inputs">
              <label class="ot-coord-field">
                <span>{{ 'map.coordinates.latLabel' | otTranslate }}</span>
                <input
                  type="text"
                  readonly
                  inputmode="none"
                  data-testid="finish-lat-input"
                  [value]="finishLatDisplay()"
                  [placeholder]="'map.coordinates.finishPlaceholder' | otTranslate"
                />
              </label>
              <label class="ot-coord-field">
                <span>{{ 'map.coordinates.lngLabel' | otTranslate }}</span>
                <input
                  type="text"
                  readonly
                  inputmode="none"
                  data-testid="finish-lng-input"
                  [value]="finishLngDisplay()"
                  [placeholder]="'map.coordinates.finishPlaceholder' | otTranslate"
                />
              </label>
            </div>
          </div>

          <div class="ot-actions">
            <button
              type="button"
              class="ot-btn ot-btn--primary"
              data-testid="create-track-btn"
              [disabled]="!canCreateTrack()"
              (click)="onCreateTrack()"
            >
              {{ 'map.actions.createTrack' | otTranslate }}
            </button>
            <button
              type="button"
              class="ot-btn"
              data-testid="clear-all-btn"
              (click)="onClearAll()"
            >
              {{ 'map.actions.clearAll' | otTranslate }}
            </button>
            <button
              type="button"
              class="ot-btn ot-btn--secondary"
              data-testid="create-gpx-btn"
              [disabled]="!hasValidRoute()"
              (click)="onCreateGpx()"
            >
              {{ 'map.actions.createGpx' | otTranslate }}
            </button>
          </div>
        </section>

        @if (routeRequests.lastError(); as err) {
          <div class="ot-banner ot-banner--error" role="alert" data-testid="route-error-banner">
            <strong class="ot-banner__title">{{ 'map.route.errorTitle' | otTranslate }}</strong>
            <p class="ot-banner__text">
              {{
                err.i18nKey
                  | otTranslate: (err.retryAfterSeconds ? { seconds: err.retryAfterSeconds } : undefined)
              }}
            </p>
            <div class="ot-banner__actions">
              @if (err.retryable && canCreateTrack()) {
                <button
                  type="button"
                  class="ot-btn ot-btn--small"
                  data-testid="retry-route-btn"
                  (click)="onCreateTrack()"
                >
                  {{ 'map.actions.retryRoute' | otTranslate }}
                </button>
              }
              <button
                type="button"
                class="ot-btn ot-btn--small"
                (click)="routeRequests.clearError()"
              >
                {{ 'map.actions.dismissError' | otTranslate }}
              </button>
            </div>
          </div>
        }

        @if (routeRequests.wasReplayed() && hasValidRoute()) {
          <p class="ot-status-chip ot-status-chip--info" role="status" data-testid="route-replayed-notice">
            {{ 'map.route.replayedNotice' | otTranslate }}
          </p>
        }

        @if (gpxDownloadedNotice()) {
          <p class="ot-status-chip ot-status-chip--info" role="status" data-testid="gpx-downloaded-notice">
            {{ 'map.route.gpxDownloaded' | otTranslate }}
          </p>
        }

        @if (interactionMode() === 'rate' && viewportError(); as vpErr) {
          <div class="ot-banner ot-banner--error" role="alert" data-testid="viewport-error-banner">
            <p class="ot-banner__text">
              {{
                vpErr.i18nKey
                  | otTranslate: (vpErr.retryAfterSeconds ? { seconds: vpErr.retryAfterSeconds } : undefined)
              }}
            </p>
          </div>
        }

        <ot-difficulty-legend [showExternalConnectorNote]="true" />

        <section class="ot-card ot-coming-soon-panel" aria-labelledby="ot-coming-soon-heading">
          <h2 id="ot-coming-soon-heading" class="ot-card__title">
            {{ 'map.comingSoon.sectionTitle' | otTranslate }}
          </h2>
          <div class="ot-coming-soon-panel__list">
            @if (hasValidRoute()) {
              <ot-coming-soon featureKey="save_route" />
            }
            <ot-coming-soon featureKey="add_waypoint" />
            <ot-coming-soon featureKey="ai_route_planner" />
          </div>
        </section>
      </aside>

      <section class="ot-map-stage">
        @if (showTruncatedHint()) {
          <div
            class="ot-map-stage__hint"
            role="status"
            aria-live="polite"
            data-testid="viewport-truncated-hint"
          >
            {{ 'map.viewport.truncatedHint' | otTranslate }}
          </div>
        }

        @if (interactionMode() === 'rate' && loadingViewportEdges()) {
          <div class="ot-map-stage__loading" role="status" aria-live="polite">
            {{ 'map.viewport.loadingEdges' | otTranslate }}
          </div>
        }

        <ot-map
          #mapComponent
          [center]="mapCenter()"
          [zoom]="mapZoom()"
          [minZoom]="minZoom"
          [maxZoom]="maxZoom"
          [interactionMode]="interactionMode()"
          [showModeToggle]="true"
          [networkLayerMinZoom]="networkLayerMinZoom()"
          [markers]="mapMarkers()"
          [polylines]="routePolylines()"
          [edges]="renderedEdges()"
          (interactionModeChange)="onInteractionModeChange($event)"
          (viewportChange)="onViewportChange($event)"
          (mapClick)="onMapClick($event)"
          (edgeSelect)="onEdgeSelect($event)"
        />
      </section>

      <ot-edge-disambiguation-dialog
        [open]="disambiguationOpen()"
        [candidates]="disambiguationCandidates()"
        (edgeChosen)="onDisambiguationEdgeChosen($event)"
        (closed)="closeDisambiguation()"
      />

      <ot-edge-rating-dialog
        [open]="ratingDialogOpen()"
        [edgeId]="ratingTargetEdge()?.edgeId ?? null"
        [initialAvgDifficulty]="ratingTargetEdge()?.avgDifficulty ?? null"
        [initialDisplayLevel]="ratingTargetEdge()?.displayLevel ?? null"
        [initialReportCount]="ratingTargetEdge()?.reportCount ?? null"
        (ratingSaved)="onEdgeRatingSaved($event)"
        (closed)="closeRatingDialog()"
      />
    </div>
  `,
  styles: [
    `
      :host { display: block; inline-size: 100%; }
      .ot-map-page { display: grid; grid-template-columns: minmax(0, 1fr); gap: 1rem; inline-size: 100%; padding: 0.75rem; box-sizing: border-box; overflow-x: clip; text-align: start; }
      @media (min-width: 900px) { .ot-map-page { grid-template-columns: minmax(20rem, 24rem) minmax(0, 1fr); align-items: start; padding-inline: 1rem; } }
      .ot-map-panel, .ot-card, .ot-coord-group, .ot-banner { display: flex; flex-direction: column; min-inline-size: 0; }
      .ot-map-panel { gap: 0.75rem; }
      .ot-map-panel__title { margin: 0; font-size: 1.25rem; font-weight: 700; color: var(--ot-color-text, #0f172a); }
      .ot-map-panel__hint, .ot-card__step-hint { margin: 0.25rem 0 0; font-size: 0.85rem; color: var(--ot-color-text-muted, #475569); }
      .ot-map-stage { position: relative; min-inline-size: 0; block-size: clamp(22rem, 68dvh, 48rem); }
      .ot-map-stage__hint, .ot-map-stage__loading { position: absolute; inset-block-end: 0.75rem; inset-inline: 0.75rem; z-index: 450; max-inline-size: 30rem; padding: 0.5rem 0.75rem; border-radius: var(--ot-radius-sm, 0.375rem); background: rgba(15, 23, 42, 0.9); color: #fff; font-size: 0.8125rem; }
      .ot-map-stage__loading { inset-block: 0.75rem auto; inset-inline-start: auto; }
      .ot-card { gap: 0.625rem; padding: 0.875rem; border: 1px solid var(--ot-color-border, #cbd5e1); border-radius: var(--ot-radius-md, 0.5rem); background: var(--ot-color-surface, #fff); }
      .ot-card__title, .ot-banner__title, .ot-banner__text { margin: 0; }
      .ot-card__title { font-size: 0.9375rem; font-weight: 700; }
      .ot-coord-group { gap: 0.5rem; padding: 0.625rem; border-radius: var(--ot-radius-sm, 0.375rem); border: 1px solid var(--ot-color-border, #e2e8f0); background: var(--ot-color-surface-subtle, #f8fafc); }
      .ot-coord-group--active { border-color: var(--ot-color-primary, #1b5e20); background: #f0fdf4; }
      .ot-coord-group__label { display: flex; align-items: center; gap: 0.5rem; font-size: 0.875rem; font-weight: 700; }
      .ot-coord-badge { display: inline-flex; align-items: center; justify-content: center; inline-size: 1.5rem; block-size: 1.5rem; border-radius: 999px; color: #fff; font-size: 0.75rem; font-weight: 700; }
      .ot-coord-badge--start { background: var(--ot-color-primary, #1b5e20); }
      .ot-coord-badge--finish { background: #1d4ed8; }
      .ot-coord-group__inputs { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0.5rem; }
      .ot-coord-field { display: flex; flex-direction: column; gap: 0.2rem; font-size: 0.75rem; color: var(--ot-color-text-muted, #475569); }
      .ot-coord-field input { inline-size: 100%; min-inline-size: 0; min-block-size: 2.25rem; padding: 0.25rem 0.5rem; box-sizing: border-box; border: 1px solid var(--ot-color-border, #cbd5e1); border-radius: var(--ot-radius-sm, 0.375rem); background: var(--ot-color-surface, #fff); color: var(--ot-color-text, #0f172a); font-size: 0.8125rem; }
      .ot-actions, .ot-banner__actions, .ot-coming-soon-panel__list { display: flex; flex-wrap: wrap; gap: 0.5rem; }
      .ot-btn { flex: 1 1 7.5rem; min-block-size: 2.75rem; padding: 0.5rem 0.75rem; border: 1px solid var(--ot-color-border, #cbd5e1); border-radius: var(--ot-radius-sm, 0.375rem); background: var(--ot-color-surface, #fff); color: var(--ot-color-text, #0f172a); font-size: 0.875rem; font-weight: 600; cursor: pointer; }
      .ot-btn--primary, .ot-banner__cta { border-color: var(--ot-color-primary, #1b5e20); background: var(--ot-color-primary, #1b5e20); color: #fff; }
      .ot-btn--secondary { border-color: #0f766e; background: #0f766e; color: #fff; }
      .ot-btn--small { flex: 0 1 auto; min-block-size: 2.25rem; font-size: 0.8125rem; }
      .ot-btn:disabled { opacity: 0.5; cursor: not-allowed; }
      .ot-banner { gap: 0.45rem; padding: 0.75rem; border-radius: var(--ot-radius-md, 0.5rem); font-size: 0.875rem; }
      .ot-banner--lock { background: #fffbeb; border: 1px solid #fcd34d; color: #78350f; }
      .ot-banner--error { background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; }
      .ot-banner__cta { display: inline-flex; align-items: center; justify-content: center; align-self: flex-start; min-block-size: 2.5rem; padding: 0.375rem 0.875rem; border-radius: var(--ot-radius-sm, 0.375rem); font-weight: 600; text-decoration: none; }
      .ot-status-chip { margin: 0; padding: 0.5rem 0.75rem; border-radius: var(--ot-radius-sm, 0.375rem); background: var(--ot-color-surface-subtle, #f1f5f9); border: 1px solid var(--ot-color-border, #cbd5e1); font-size: 0.8125rem; }
      .ot-status-chip--info { background: #eff6ff; border-color: #bfdbfe; color: #1e40af; }
    `,
  ],
})
export class TrackMapPageComponent implements OnInit {
  private readonly api = inject(OnTrackApiClient);
  private readonly apiError = inject(ApiErrorService);
  private readonly i18n = inject(I18nService);
  private readonly ngZone = inject(NgZone);
  private readonly destroyRef = inject(DestroyRef);
  private readonly injectedGeolocation = inject(OT_GEOLOCATION, { optional: true });
  readonly routeRequests = inject(RouteRequestService);

  private readonly mapComponent = viewChild<OtMapComponent>('mapComponent');
  private readonly searchBar = viewChild<MapSearchBarComponent>('searchBar');

  readonly minZoom = MIN_MAP_ZOOM;
  readonly maxZoom = MAX_MAP_ZOOM;

  private readonly mapCenterSignal = signal<CoordinateSchema>({ ...ISRAEL_DEFAULT_CENTER });
  private readonly mapZoomSignal = signal<number>(DEFAULT_MAP_ZOOM);
  private readonly currentViewportSignal = signal<OtMapViewport | null>(null);
  private readonly interactionModeSignal = signal<MapInteractionMode>('plan');
  private readonly networkLayerMinZoomSignal = signal<number>(DEFAULT_NETWORK_LAYER_MIN_ZOOM);

  private readonly entitlementSignal = signal<EntitlementResponse | null>(null);
  private readonly currentLocationSignal = signal<CoordinateSchema | null>(null);
  private readonly searchResultSignal = signal<LocationSearchResultSchema | null>(null);
  private readonly startPointSignal = signal<CoordinateSchema | null>(null);
  private readonly finishPointSignal = signal<CoordinateSchema | null>(null);
  private readonly routeSegmentsSignal = signal<readonly RouteSegmentSchema[]>([]);
  private readonly gpxDownloadedNoticeSignal = signal<boolean>(false);

  private readonly viewportEdgesSignal = signal<readonly NetworkEdgeSchema[]>([]);
  private readonly viewportTruncatedSignal = signal<boolean>(false);
  private readonly loadingViewportEdgesSignal = signal<boolean>(false);
  private readonly viewportErrorSignal = signal<ViewportErrorState | null>(null);

  private readonly disambiguationCandidatesSignal = signal<readonly NearbyEdgeMatch[]>([]);
  private readonly disambiguationOpenSignal = signal<boolean>(false);
  private readonly ratingTargetEdgeSignal = signal<RatableEdgeCandidate | null>(null);
  private readonly ratingDialogOpenSignal = signal<boolean>(false);

  private readonly viewportFetch$ = new Subject<OtMapViewport | null>();

  readonly mapCenter = this.mapCenterSignal.asReadonly();
  readonly mapZoom = this.mapZoomSignal.asReadonly();
  readonly interactionMode = this.interactionModeSignal.asReadonly();
  readonly networkLayerMinZoom = this.networkLayerMinZoomSignal.asReadonly();
  readonly entitlement = this.entitlementSignal.asReadonly();
  readonly startPoint = this.startPointSignal.asReadonly();
  readonly finishPoint = this.finishPointSignal.asReadonly();
  readonly routeSegments = this.routeSegmentsSignal.asReadonly();
  readonly gpxDownloadedNotice = this.gpxDownloadedNoticeSignal.asReadonly();
  readonly viewportEdges = this.viewportEdgesSignal.asReadonly();
  readonly viewportTruncated = this.viewportTruncatedSignal.asReadonly();
  readonly loadingViewportEdges = this.loadingViewportEdgesSignal.asReadonly();
  readonly viewportError = this.viewportErrorSignal.asReadonly();
  readonly disambiguationCandidates = this.disambiguationCandidatesSignal.asReadonly();
  readonly disambiguationOpen = this.disambiguationOpenSignal.asReadonly();
  readonly ratingTargetEdge = this.ratingTargetEdgeSignal.asReadonly();
  readonly ratingDialogOpen = this.ratingDialogOpenSignal.asReadonly();

  readonly nextRequiredStep = computed<'start' | 'finish' | 'ready'>(() => {
    if (!this.startPointSignal()) {
      return 'start';
    }
    if (!this.finishPointSignal()) {
      return 'finish';
    }
    return 'ready';
  });

  readonly startLatDisplay = computed(() => formatCoordinate3(this.startPointSignal()?.lat));
  readonly startLngDisplay = computed(() => formatCoordinate3(this.startPointSignal()?.lng));
  readonly finishLatDisplay = computed(() => formatCoordinate3(this.finishPointSignal()?.lat));
  readonly finishLngDisplay = computed(() => formatCoordinate3(this.finishPointSignal()?.lng));

  readonly remainingRequiredTracks = computed<number>(() => {
    const ent = this.entitlementSignal();
    if (!ent) {
      return 0;
    }
    return Math.max(0, ent.min_required_tracks - ent.qualifying_count);
  });

  readonly hasValidRoute = computed<boolean>(() =>
    hasValidRoutePoints(this.routeSegmentsSignal()),
  );

  readonly canCreateTrack = computed<boolean>(() => {
    const start = this.startPointSignal();
    const finish = this.finishPointSignal();
    if (!start || !finish || this.routeRequests.inFlight()) {
      return false;
    }
    if (this.entitlementSignal()?.allowed) {
      return true;
    }
    return this.routeRequests.canRetryPendingRequest(start, finish);
  });

  readonly showTruncatedHint = computed<boolean>(
    () => this.interactionModeSignal() === 'rate' && this.viewportTruncatedSignal(),
  );

  readonly ratableCandidates = computed<readonly RatableEdgeCandidate[]>(() =>
    mergeRatableEdges(this.viewportEdgesSignal(), this.routeSegmentsSignal()),
  );

  readonly mapMarkers = computed<readonly OtMapMarker[]>(() => {
    this.i18n.language();
    const markers: OtMapMarker[] = [];

    const loc = this.currentLocationSignal();
    if (loc) {
      markers.push({
        id: 'current-location',
        kind: 'custom',
        position: loc,
        label: this.i18n.translate('map.coordinates.currentLocationMarker'),
      });
    }

    const search = this.searchResultSignal();
    if (search) {
      markers.push({
        id: 'search',
        kind: 'search',
        position: { lat: search.lat, lng: search.lng },
        label: search.display_name,
      });
    }

    const start = this.startPointSignal();
    if (start) {
      markers.push({
        id: 'start',
        kind: 'start',
        position: start,
        label: this.i18n.translate('shared.map.startMarker'),
      });
    }

    const finish = this.finishPointSignal();
    if (finish) {
      markers.push({
        id: 'finish',
        kind: 'finish',
        position: finish,
        label: this.i18n.translate('shared.map.finishMarker'),
      });
    }

    return markers;
  });

  readonly routePolylines = computed<readonly OtMapPolyline[]>(() =>
    this.routeSegmentsSignal().map((segment, index) => {
      if (segment.source === 'external') {
        return {
          id: `route-ext-${index}`,
          source: 'external',
          points: segment.points,
        };
      }
      return {
        id: `route-net-${segment.edge_id ?? index}-${index}`,
        source: 'network',
        displayLevel: resolveSegmentDisplayLevel(segment),
        points: segment.points,
      };
    }),
  );

  readonly renderedEdges = computed<readonly OtMapEdge[]>(() => {
    if (this.interactionModeSignal() !== 'rate') {
      return [];
    }
    const activeEdgeId = this.ratingTargetEdgeSignal()?.edgeId ?? null;
    return this.viewportEdgesSignal().map((edge) => ({
      edgeId: edge.edge_id,
      points: edge.points,
      displayLevel: edge.display_level,
      avgDifficulty: edge.avg_difficulty,
      reportCount: edge.report_count,
      selected: activeEdgeId === edge.edge_id && this.ratingDialogOpenSignal(),
    }));
  });

  private destroyed = false;

  constructor() {
    registerMapI18nScope(this.i18n);
    this.setupViewportEdgeStream();
    this.destroyRef.onDestroy(() => {
      this.destroyed = true;
      this.routeRequests.reset();
    });
  }

  ngOnInit(): void {
    this.loadPublicConfig();
    this.loadEntitlement();
    this.requestUserGeolocation();
  }

  onInteractionModeChange(mode: MapInteractionMode): void {
    if (mode === this.interactionModeSignal()) {
      return;
    }
    this.interactionModeSignal.set(mode);
    if (mode === 'rate') {
      this.viewportFetch$.next(this.getEffectiveViewport());
    } else {
      this.viewportFetch$.next(null);
      this.viewportTruncatedSignal.set(false);
      this.viewportErrorSignal.set(null);
    }
  }

  onViewportChange(viewport: OtMapViewport): void {
    this.currentViewportSignal.set(viewport);
    if (this.interactionModeSignal() === 'rate') {
      this.viewportFetch$.next(viewport);
    }
  }

  onMapClick(position: CoordinateSchema): void {
    if (this.interactionModeSignal() === 'rate') {
      this.handleRateModeSelection(position);
      return;
    }

    this.gpxDownloadedNoticeSignal.set(false);
    const start = this.startPointSignal();
    const finish = this.finishPointSignal();

    if (!start) {
      this.startPointSignal.set(position);
    } else if (!finish) {
      this.finishPointSignal.set(position);
    } else {
      // AC-19: 3rd click sets new Start and clears Finish while retaining drawn route.
      this.startPointSignal.set(position);
      this.finishPointSignal.set(null);
    }

    this.routeRequests.onEndpointsChanged(this.startPointSignal(), this.finishPointSignal());
  }

  onEdgeSelect(event: OtMapEdgeClickEvent): void {
    if (this.interactionModeSignal() !== 'rate') {
      return;
    }
    this.handleRateModeSelection(event.position, event.edge.edgeId);
  }

  onSearchAction(event: MapSearchSelectionEvent): void {
    const position: CoordinateSchema = { lat: event.result.lat, lng: event.result.lng };
    if (event.action === 'focus') {
      this.searchResultSignal.set(event.result);
      const targetZoom = Math.min(
        this.maxZoom,
        Math.max(this.getCurrentZoom(), SEARCH_FOCUS_MIN_ZOOM),
      );
      this.mapCenterSignal.set(position);
      this.mapZoomSignal.set(targetZoom);
      this.mapComponent()?.setView(position, targetZoom);
      return;
    }

    this.gpxDownloadedNoticeSignal.set(false);
    if (event.action === 'set_start') {
      this.startPointSignal.set(position);
    } else {
      this.finishPointSignal.set(position);
    }
    this.routeRequests.onEndpointsChanged(this.startPointSignal(), this.finishPointSignal());
  }

  onSearchCleared(): void {
    this.searchResultSignal.set(null);
  }

  onCreateTrack(): void {
    const start = this.startPointSignal();
    const finish = this.finishPointSignal();
    if (!start || !finish || !this.canCreateTrack()) {
      return;
    }

    // AC-23: Clear previously rendered route immediately when starting calculation.
    this.routeSegmentsSignal.set([]);
    this.gpxDownloadedNoticeSignal.set(false);

    this.routeRequests
      .calculateRoute(start, finish)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({
        next: (response) => {
          this.routeSegmentsSignal.set(response.segments ?? []);
          this.loadEntitlement();
        },
        error: () => {
          // AC-29: Zero partial route geometry on error; Create GPX stays disabled.
          this.routeSegmentsSignal.set([]);
          const lastErr = this.routeRequests.lastError();
          if (lastErr?.status === 403) {
            this.loadEntitlement();
          }
        },
      });
  }

  onClearAll(): void {
    this.startPointSignal.set(null);
    this.finishPointSignal.set(null);
    this.currentLocationSignal.set(null);
    this.searchResultSignal.set(null);
    this.routeSegmentsSignal.set([]);
    this.gpxDownloadedNoticeSignal.set(false);
    this.routeRequests.reset();
    this.searchBar()?.clear();
  }

  onCreateGpx(): void {
    if (!this.hasValidRoute()) {
      return;
    }
    downloadRouteGpx(this.routeSegmentsSignal());
    this.gpxDownloadedNoticeSignal.set(true);
  }

  onDisambiguationEdgeChosen(edge: RatableEdgeCandidate): void {
    this.disambiguationOpenSignal.set(false);
    this.disambiguationCandidatesSignal.set([]);
    this.openRatingDialogForEdge(edge);
  }

  closeDisambiguation(): void {
    this.disambiguationOpenSignal.set(false);
    this.disambiguationCandidatesSignal.set([]);
  }

  onEdgeRatingSaved(event: EdgeRatingSubmittedEvent): void {
    const { edgeId, response } = event;
    this.viewportEdgesSignal.update((edges) =>
      edges.map((edge) =>
        edge.edge_id === edgeId
          ? {
              ...edge,
              avg_difficulty: response.avg_difficulty,
              display_level: response.display_level,
              report_count: response.report_count,
            }
          : edge,
      ),
    );

    this.routeSegmentsSignal.update((segments) =>
      segments.map((segment) =>
        segment.source === 'network' && segment.edge_id === edgeId
          ? {
              ...segment,
              avg_difficulty: response.avg_difficulty,
              display_level: response.display_level,
            }
          : segment,
      ),
    );
  }

  closeRatingDialog(): void {
    this.ratingDialogOpenSignal.set(false);
    this.ratingTargetEdgeSignal.set(null);
  }

  private handleRateModeSelection(position: CoordinateSchema, clickedEdgeId?: number): void {
    const resolution = resolveEdgeClick(
      position,
      this.ratableCandidates(),
      this.getCurrentZoom(),
      clickedEdgeId,
    );

    if (resolution.kind === 'none') {
      return;
    }
    if (resolution.kind === 'single') {
      this.openRatingDialogForEdge(resolution.edge);
      return;
    }

    this.disambiguationCandidatesSignal.set(resolution.candidates);
    this.disambiguationOpenSignal.set(true);
  }

  private openRatingDialogForEdge(edge: RatableEdgeCandidate): void {
    this.ratingTargetEdgeSignal.set(edge);
    this.ratingDialogOpenSignal.set(true);
  }

  private setupViewportEdgeStream(): void {
    this.viewportFetch$
      .pipe(
        switchMap((viewport) => {
          if (
            !viewport ||
            this.interactionModeSignal() !== 'rate' ||
            viewport.zoom < this.networkLayerMinZoomSignal()
          ) {
            this.loadingViewportEdgesSignal.set(false);
            this.viewportEdgesSignal.set([]);
            this.viewportTruncatedSignal.set(false);
            this.viewportErrorSignal.set(null);
            return EMPTY;
          }

          const { west, south, east, north } = viewport.bounds;
          const bbox = `${west},${south},${east},${north}`;
          const zoom = Math.round(viewport.zoom);

          this.loadingViewportEdgesSignal.set(true);
          this.viewportErrorSignal.set(null);

          return this.api.getNetworkEdges({ bbox, zoom }).pipe(
            tap((response) => {
              this.viewportEdgesSignal.set(response.edges ?? []);
              this.viewportTruncatedSignal.set(Boolean(response.truncated));
              this.viewportErrorSignal.set(null);
            }),
            catchError((error: unknown) => {
              const normalized = this.apiError.getNormalizedError(error);
              this.viewportErrorSignal.set({
                i18nKey: this.i18n.hasKey(normalized.i18nKey)
                  ? normalized.i18nKey
                  : FALLBACK_ERROR_I18N_KEY,
                retryAfterSeconds: normalized.retryAfterSeconds,
              });
              this.viewportTruncatedSignal.set(normalized.code === 'VIEWPORT_TOO_LARGE');
              return EMPTY;
            }),
            finalize(() => {
              this.loadingViewportEdgesSignal.set(false);
            }),
          );
        }),
        takeUntilDestroyed(this.destroyRef),
      )
      .subscribe();
  }

  private loadPublicConfig(): void {
    this.api
      .getPublicConfig()
      .pipe(
        catchError(() => EMPTY),
        takeUntilDestroyed(this.destroyRef),
      )
      .subscribe((config) => {
        if (
          typeof config.network_layer_min_zoom === 'number' &&
          Number.isFinite(config.network_layer_min_zoom)
        ) {
          const previousMinZoom = this.networkLayerMinZoomSignal();
          this.networkLayerMinZoomSignal.set(config.network_layer_min_zoom);
          if (
            this.interactionModeSignal() === 'rate' &&
            config.network_layer_min_zoom !== previousMinZoom
          ) {
            this.viewportFetch$.next(this.getEffectiveViewport());
          }
        }
      });
  }

  private loadEntitlement(): void {
    this.api
      .getMyEntitlement()
      .pipe(
        catchError(() => EMPTY),
        takeUntilDestroyed(this.destroyRef),
      )
      .subscribe((entitlement) => {
        this.entitlementSignal.set(entitlement);
      });
  }

  private requestUserGeolocation(): void {
    const provider =
      this.injectedGeolocation !== null && this.injectedGeolocation !== undefined
        ? this.injectedGeolocation
        : this.injectedGeolocation === null
          ? null
          : typeof navigator !== 'undefined' && navigator.geolocation
            ? navigator.geolocation
            : null;

    if (!provider) {
      return;
    }

    try {
      this.ngZone.runOutsideAngular(() => {
        provider.getCurrentPosition(
          (pos) => {
            if (this.destroyed) {
              return;
            }
            const lat = pos.coords?.latitude;
            const lng = pos.coords?.longitude;
            if (typeof lat !== 'number' || typeof lng !== 'number' || !Number.isFinite(lat) || !Number.isFinite(lng)) {
              return;
            }
            this.ngZone.run(() => {
              const nextCenter: CoordinateSchema = { lat, lng };
              this.currentLocationSignal.set(nextCenter);
              this.mapCenterSignal.set(nextCenter);
              this.mapComponent()?.setView(nextCenter, DEFAULT_MAP_ZOOM);
            });
          },
          () => {
            // AC-17: Denied/unavailable geolocation falls back silently to Israel default center.
          },
          { enableHighAccuracy: false, timeout: 8000, maximumAge: 60000 },
        );
      });
    } catch {
      // Silent fallback on restricted browser environments.
    }
  }

  private getCurrentZoom(): number {
    return (
      this.currentViewportSignal()?.zoom ??
      this.mapComponent()?.getViewport()?.zoom ??
      this.mapZoomSignal()
    );
  }

  private getEffectiveViewport(): OtMapViewport | null {
    return this.currentViewportSignal() ?? this.mapComponent()?.getViewport() ?? null;
  }
}
