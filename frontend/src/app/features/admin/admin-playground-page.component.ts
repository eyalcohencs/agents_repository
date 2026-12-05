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
import { FormControl, FormGroup, ReactiveFormsModule } from '@angular/forms';
import { finalize } from 'rxjs';
import {
  OnTrackApiClient,
  type CoordinateSchema,
  type DifficultyLevel,
  type RouteCreateResponse,
  type RouteDiagnosticsSchema,
  type RouteSegmentSchema,
} from '../../api-client';
import {
  ApiErrorService,
  I18nService,
  LoadingOverlayService,
  OtDirDirective,
  OtTranslatePipe,
  type NormalizedApiError,
  type TranslationParams,
} from '../../core';
import {
  DEFAULT_MAP_ZOOM,
  ISRAEL_DEFAULT_CENTER,
  MAX_MAP_ZOOM,
  MIN_MAP_ZOOM,
  difficultyToDisplayLevel,
} from '../../shared/contracts';
import {
  OtMapComponent,
  type OtMapMarker,
  type OtMapPolyline,
} from '../../shared/map';
import { OtDifficultyLegendComponent } from '../../shared/ui';
import { registerAdminI18nScope, resolveAdminErrorKey } from './admin-i18n';
import { computeBoundsForCoordinates } from './admin-network-cache.service';

type CoordinateInputForm = FormGroup<{
  startLat: FormControl<string>;
  startLng: FormControl<string>;
  endLat: FormControl<string>;
  endLng: FormControl<string>;
}>;

function generateUuidV4(): string {
  if (typeof globalThis.crypto !== 'undefined' && typeof globalThis.crypto.randomUUID === 'function') {
    return globalThis.crypto.randomUUID();
  }
  const bytes = new Uint8Array(16);
  if (typeof globalThis.crypto !== 'undefined' && typeof globalThis.crypto.getRandomValues === 'function') {
    globalThis.crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < 16; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function parseCoordinateValue(raw: string, min: number, max: number): number | null {
  const trimmed = raw.trim();
  if (trimmed.length === 0) {
    return null;
  }
  const num = Number(trimmed);
  if (!Number.isFinite(num) || num < min || num > max) {
    return null;
  }
  return num;
}

function resolveSegmentDisplayLevel(segment: RouteSegmentSchema): DifficultyLevel {
  if (segment.display_level === 1 || segment.display_level === 2 || segment.display_level === 3) {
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
  selector: 'ot-admin-playground-page',
  standalone: true,
  imports: [
    ReactiveFormsModule,
    OtDirDirective,
    OtTranslatePipe,
    OtMapComponent,
    OtDifficultyLegendComponent,
  ],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <section class="ot-playground" otDir data-testid="admin-playground-page">
      <header class="ot-playground__header">
        <div>
          <h2 class="ot-playground__title">{{ 'admin.playground.title' | otTranslate }}</h2>
          <p class="ot-playground__desc">{{ 'admin.playground.description' | otTranslate }}</p>
        </div>
        <span class="ot-exempt-badge" data-testid="admin-exempt-badge">
          {{ 'admin.playground.adminExemptBadge' | otTranslate }}
        </span>
      </header>

      <div class="ot-playground__layout">
        <aside
          class="ot-card ot-playground__controls"
          [attr.aria-label]="'admin.playground.controlsLabel' | otTranslate"
        >
          <p class="ot-playground__hint">{{ 'admin.playground.mapHint' | otTranslate }}</p>

          <form
            class="ot-playground__form"
            [formGroup]="coordForm"
            (ngSubmit)="createRoute()"
            novalidate
          >
            <div class="ot-coord-grid">
              <label class="ot-coord-field">
                <span>{{ 'admin.playground.fields.startLat' | otTranslate }}</span>
                <input
                  type="text"
                  inputmode="decimal"
                  class="ot-input"
                  formControlName="startLat"
                  (input)="syncPointsFromInputs()"
                  data-testid="playground-start-lat"
                />
              </label>

              <label class="ot-coord-field">
                <span>{{ 'admin.playground.fields.startLng' | otTranslate }}</span>
                <input
                  type="text"
                  inputmode="decimal"
                  class="ot-input"
                  formControlName="startLng"
                  (input)="syncPointsFromInputs()"
                  data-testid="playground-start-lng"
                />
              </label>

              <label class="ot-coord-field">
                <span>{{ 'admin.playground.fields.endLat' | otTranslate }}</span>
                <input
                  type="text"
                  inputmode="decimal"
                  class="ot-input"
                  formControlName="endLat"
                  (input)="syncPointsFromInputs()"
                  data-testid="playground-end-lat"
                />
              </label>

              <label class="ot-coord-field">
                <span>{{ 'admin.playground.fields.endLng' | otTranslate }}</span>
                <input
                  type="text"
                  inputmode="decimal"
                  class="ot-input"
                  formControlName="endLng"
                  (input)="syncPointsFromInputs()"
                  data-testid="playground-end-lng"
                />
              </label>
            </div>

            @if (coordValidationError()) {
              <p class="ot-alert ot-alert--error" role="alert" data-testid="playground-coord-error">
                {{ 'admin.playground.validation.invalidCoordinates' | otTranslate }}
              </p>
            }

            <div class="ot-playground__actions">
              <button
                type="submit"
                class="ot-btn ot-btn-primary"
                [disabled]="submitting() || !canSubmit()"
                data-testid="playground-create-track-btn"
              >
                {{ 'admin.playground.actions.createTrack' | otTranslate }}
              </button>

              <button
                type="button"
                class="ot-btn"
                [disabled]="submitting()"
                data-testid="playground-clear-all-btn"
                (click)="clearAll()"
              >
                {{ 'admin.playground.actions.clearAll' | otTranslate }}
              </button>
            </div>
          </form>

          @if (error(); as err) {
            <div class="ot-alert ot-alert--error" role="alert" data-testid="playground-api-error">
              {{ errorKey(err) | otTranslate: errorParams(err) }}
            </div>
          }

          @if (routeResponse(); as res) {
            <div class="ot-alert ot-alert--success" role="status" data-testid="playground-route-status">
              <span>
                {{ 'admin.playground.route.ready' | otTranslate: { count: res.segments.length } }}
              </span>
              @if (res.replayed) {
                <span class="ot-replayed-badge" data-testid="playground-replayed-badge">
                  {{ 'admin.playground.route.replayedBadge' | otTranslate }}
                </span>
              }
            </div>
          }

          @if (diagnostics(); as diag) {
            <section
              class="ot-diagnostics"
              [attr.aria-label]="'admin.playground.diagnostics.title' | otTranslate"
              data-testid="playground-diagnostics-panel"
            >
              <h3 class="ot-diagnostics__title">
                {{ 'admin.playground.diagnostics.title' | otTranslate }}
              </h3>

              <dl class="ot-diagnostics__list">
                <div class="ot-diagnostics__row">
                  <dt>{{ 'admin.playground.diagnostics.requestId' | otTranslate }}</dt>
                  <dd data-testid="diag-request-id"><bdi>{{ routeResponse()?.request_id }}</bdi></dd>
                </div>
                <div class="ot-diagnostics__row">
                  <dt>{{ 'admin.playground.diagnostics.branch' | otTranslate }}</dt>
                  <dd data-testid="diag-branch">{{ branchKey(diag.branch) | otTranslate }}</dd>
                </div>
                <div class="ot-diagnostics__row">
                  <dt>{{ 'admin.playground.diagnostics.algorithm' | otTranslate }}</dt>
                  <dd data-testid="diag-algorithm"><bdi>{{ diag.algorithm }}</bdi></dd>
                </div>
                <div class="ot-diagnostics__row">
                  <dt>{{ 'admin.playground.diagnostics.costMode' | otTranslate }}</dt>
                  <dd data-testid="diag-cost-mode">{{ costModeKey(diag.cost_mode) | otTranslate }}</dd>
                </div>
                <div class="ot-diagnostics__row">
                  <dt>{{ 'admin.playground.diagnostics.entryNodeId' | otTranslate }}</dt>
                  <dd data-testid="diag-entry-node-id">
                    @if (diag.entry_node_id !== null && diag.entry_node_id !== undefined) {
                      <bdi>{{ diag.entry_node_id }}</bdi>
                    } @else {
                      {{ 'admin.playground.diagnostics.notAvailable' | otTranslate }}
                    }
                  </dd>
                </div>
                <div class="ot-diagnostics__row">
                  <dt>{{ 'admin.playground.diagnostics.exitNodeId' | otTranslate }}</dt>
                  <dd data-testid="diag-exit-node-id">
                    @if (diag.exit_node_id !== null && diag.exit_node_id !== undefined) {
                      <bdi>{{ diag.exit_node_id }}</bdi>
                    } @else {
                      {{ 'admin.playground.diagnostics.notAvailable' | otTranslate }}
                    }
                  </dd>
                </div>
                <div class="ot-diagnostics__row">
                  <dt>{{ 'admin.playground.diagnostics.entryDistanceM' | otTranslate }}</dt>
                  <dd data-testid="diag-entry-distance-m">
                    @if (diag.entry_distance_m !== null && diag.entry_distance_m !== undefined) {
                      <bdi>{{ 'admin.playground.diagnostics.metersValue' | otTranslate: { value: formatNumber(diag.entry_distance_m) } }}</bdi>
                    } @else {
                      {{ 'admin.playground.diagnostics.notAvailable' | otTranslate }}
                    }
                  </dd>
                </div>
                <div class="ot-diagnostics__row">
                  <dt>{{ 'admin.playground.diagnostics.exitDistanceM' | otTranslate }}</dt>
                  <dd data-testid="diag-exit-distance-m">
                    @if (diag.exit_distance_m !== null && diag.exit_distance_m !== undefined) {
                      <bdi>{{ 'admin.playground.diagnostics.metersValue' | otTranslate: { value: formatNumber(diag.exit_distance_m) } }}</bdi>
                    } @else {
                      {{ 'admin.playground.diagnostics.notAvailable' | otTranslate }}
                    }
                  </dd>
                </div>
                <div class="ot-diagnostics__row">
                  <dt>{{ 'admin.playground.diagnostics.graphRevision' | otTranslate }}</dt>
                  <dd data-testid="diag-graph-revision">
                    @if (diag.graph_revision !== null && diag.graph_revision !== undefined) {
                      <bdi>{{ diag.graph_revision }}</bdi>
                    } @else {
                      {{ 'admin.playground.diagnostics.notAvailable' | otTranslate }}
                    }
                  </dd>
                </div>
                <div class="ot-diagnostics__row">
                  <dt>{{ 'admin.playground.diagnostics.internalQueryMs' | otTranslate }}</dt>
                  <dd data-testid="diag-internal-query-ms">
                    <bdi>{{ 'admin.playground.diagnostics.msValue' | otTranslate: { value: formatNumber(diag.internal_query_ms) } }}</bdi>
                  </dd>
                </div>
                <div class="ot-diagnostics__row">
                  <dt>{{ 'admin.playground.diagnostics.externalLatencyMs' | otTranslate }}</dt>
                  <dd data-testid="diag-external-latency-ms">
                    <bdi>{{ 'admin.playground.diagnostics.msValue' | otTranslate: { value: formatNumber(diag.external_latency_ms) } }}</bdi>
                  </dd>
                </div>
              </dl>
            </section>
          }
        </aside>

        <div class="ot-playground__map-column">
          <div class="ot-playground__map-stage">
            <ot-map
              #mapRef
              [center]="defaultCenter"
              [zoom]="defaultZoom"
              [minZoom]="minZoom"
              [maxZoom]="maxZoom"
              [preferCanvas]="true"
              [showModeToggle]="false"
              [markers]="markers()"
              [polylines]="routePolylines()"
              (mapClick)="onMapClick($event)"
            />
          </div>

          <ot-difficulty-legend [showExternalConnectorNote]="true" />
        </div>
      </div>
    </section>
  `,
  styles: [
    `
      .ot-playground,
      .ot-playground__controls,
      .ot-playground__form,
      .ot-playground__map-column {
        display: flex;
        flex-direction: column;
        gap: 0.75rem;
        min-inline-size: 0;
        text-align: start;
      }
      .ot-playground__header {
        display: flex;
        flex-wrap: wrap;
        align-items: flex-start;
        justify-content: space-between;
        gap: 0.75rem;
      }
      .ot-playground__title {
        margin: 0;
        font-size: 1.25rem;
        font-weight: 700;
      }
      .ot-playground__desc {
        margin-block: 0.25rem 0;
        font-size: 0.9375rem;
        color: var(--ot-color-text-muted);
      }
      .ot-exempt-badge {
        display: inline-flex;
        align-items: center;
        padding-block: 0.25rem;
        padding-inline: 0.75rem;
        border-radius: 9999px;
        background-color: #dcfce7;
        color: #166534;
        font-size: 0.8125rem;
        font-weight: 600;
      }
      .ot-playground__layout {
        display: grid;
        grid-template-columns: minmax(18rem, 24rem) minmax(0, 1fr);
        gap: 1rem;
        align-items: start;
      }
      .ot-playground__hint {
        margin: 0;
        font-size: 0.875rem;
        color: var(--ot-color-text-muted);
      }
      .ot-coord-grid {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 0.5rem;
      }
      .ot-coord-field {
        display: flex;
        flex-direction: column;
        gap: 0.25rem;
        font-size: 0.8125rem;
        font-weight: 600;
      }
      .ot-input {
        inline-size: 100%;
        min-block-size: 2.75rem;
        padding-block: 0.5rem;
        padding-inline: 0.5rem;
        border: 1px solid var(--ot-color-border);
        border-radius: var(--ot-radius-sm);
        background-color: var(--ot-color-surface);
        color: var(--ot-color-text);
        font-size: 0.875rem;
        box-sizing: border-box;
      }
      .ot-playground__actions {
        display: flex;
        flex-wrap: wrap;
        gap: 0.5rem;
      }
      .ot-playground__map-stage {
        block-size: 28rem;
        inline-size: 100%;
      }
      .ot-diagnostics {
        padding-block-start: 0.75rem;
        border-block-start: 1px solid var(--ot-color-border);
      }
      .ot-diagnostics__title {
        margin-block: 0 0.5rem;
        font-size: 0.9375rem;
        font-weight: 700;
      }
      .ot-diagnostics__list {
        margin: 0;
        display: flex;
        flex-direction: column;
        gap: 0.25rem;
      }
      .ot-diagnostics__row {
        display: flex;
        justify-content: space-between;
        gap: 0.5rem;
        font-size: 0.8125rem;
      }
      .ot-diagnostics__row dt {
        color: var(--ot-color-text-muted);
      }
      .ot-diagnostics__row dd {
        margin: 0;
        font-weight: 600;
        text-align: end;
        word-break: break-all;
      }
      .ot-alert {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: space-between;
        gap: 0.5rem;
        margin: 0;
        padding-block: 0.5rem;
        padding-inline: 0.75rem;
        border-radius: var(--ot-radius-sm);
        font-size: 0.875rem;
      }
      .ot-alert--success {
        background-color: #ecfdf5;
        border: 1px solid #86efac;
        color: #166534;
      }
      .ot-alert--error {
        background-color: #fef2f2;
        border: 1px solid #fca5a5;
        color: var(--ot-color-danger);
      }
      .ot-replayed-badge {
        padding-block: 0.125rem;
        padding-inline: 0.5rem;
        border-radius: 9999px;
        background-color: #dbeafe;
        color: #1d4ed8;
        font-size: 0.75rem;
        font-weight: 600;
      }
      @media (max-width: 900px) {
        .ot-playground__layout {
          grid-template-columns: minmax(0, 1fr);
        }
      }
    `,
  ],
})
export class AdminPlaygroundPageComponent {
  private readonly api = inject(OnTrackApiClient);
  private readonly loadingOverlay = inject(LoadingOverlayService);
  private readonly apiError = inject(ApiErrorService);
  private readonly i18n = inject(I18nService);
  private readonly destroyRef = inject(DestroyRef);

  private readonly mapRef = viewChild<OtMapComponent>('mapRef');

  readonly defaultCenter = ISRAEL_DEFAULT_CENTER;
  readonly defaultZoom = DEFAULT_MAP_ZOOM;
  readonly minZoom = MIN_MAP_ZOOM;
  readonly maxZoom = MAX_MAP_ZOOM;

  readonly startPoint = signal<CoordinateSchema | null>(null);
  readonly endPoint = signal<CoordinateSchema | null>(null);
  readonly submitting = signal<boolean>(false);
  readonly routeResponse = signal<RouteCreateResponse | null>(null);
  readonly error = signal<NormalizedApiError | null>(null);
  readonly coordValidationError = signal<boolean>(false);

  readonly coordForm: CoordinateInputForm = new FormGroup({
    startLat: new FormControl<string>('', { nonNullable: true }),
    startLng: new FormControl<string>('', { nonNullable: true }),
    endLat: new FormControl<string>('', { nonNullable: true }),
    endLng: new FormControl<string>('', { nonNullable: true }),
  });

  readonly canSubmit = computed<boolean>(
    () => this.startPoint() !== null && this.endPoint() !== null,
  );

  readonly diagnostics = computed<RouteDiagnosticsSchema | null>(
    () => this.routeResponse()?.diagnostics ?? null,
  );

  readonly markers = computed<readonly OtMapMarker[]>(() => {
    const result: OtMapMarker[] = [];
    const start = this.startPoint();
    if (start) {
      result.push({ id: 'playground-start', position: start, kind: 'start' });
    }
    const end = this.endPoint();
    if (end) {
      result.push({ id: 'playground-finish', position: end, kind: 'finish' });
    }
    return result;
  });

  readonly routePolylines = computed<readonly OtMapPolyline[]>(() => {
    const response = this.routeResponse();
    if (!response) {
      return [];
    }
    return response.segments
      .filter((segment) => segment.points.length >= 2)
      .map((segment, index): OtMapPolyline => {
        if (segment.source === 'external') {
          return {
            id: `playground-ext-${index}`,
            points: segment.points,
            source: 'external',
          };
        }
        return {
          id: `playground-net-${segment.edge_id ?? index}-${index}`,
          points: segment.points,
          source: 'network',
          displayLevel: resolveSegmentDisplayLevel(segment),
        };
      });
  });

  constructor() {
    registerAdminI18nScope(this.i18n);
  }

  onMapClick(position: CoordinateSchema): void {
    this.coordValidationError.set(false);
    const currentStart = this.startPoint();
    const currentEnd = this.endPoint();

    if (!currentStart) {
      this.startPoint.set(position);
      this.coordForm.patchValue({
        startLat: position.lat.toFixed(6),
        startLng: position.lng.toFixed(6),
      });
      return;
    }

    if (!currentEnd) {
      this.endPoint.set(position);
      this.coordForm.patchValue({
        endLat: position.lat.toFixed(6),
        endLng: position.lng.toFixed(6),
      });
      return;
    }

    // 3rd click pattern: reset Start to new point and clear Finish + previous route.
    this.startPoint.set(position);
    this.endPoint.set(null);
    this.routeResponse.set(null);
    this.error.set(null);
    this.coordForm.setValue({
      startLat: position.lat.toFixed(6),
      startLng: position.lng.toFixed(6),
      endLat: '',
      endLng: '',
    });
  }

  syncPointsFromInputs(): void {
    this.coordValidationError.set(false);
    const raw = this.coordForm.getRawValue();
    const sLat = parseCoordinateValue(raw.startLat, -90, 90);
    const sLng = parseCoordinateValue(raw.startLng, -180, 180);
    const eLat = parseCoordinateValue(raw.endLat, -90, 90);
    const eLng = parseCoordinateValue(raw.endLng, -180, 180);

    this.startPoint.set(sLat !== null && sLng !== null ? { lat: sLat, lng: sLng } : null);
    this.endPoint.set(eLat !== null && eLng !== null ? { lat: eLat, lng: eLng } : null);
  }

  createRoute(): void {
    if (this.submitting()) {
      return;
    }
    this.syncPointsFromInputs();
    const start = this.startPoint();
    const end = this.endPoint();

    if (!start || !end) {
      this.coordValidationError.set(true);
      return;
    }

    this.coordValidationError.set(false);
    this.error.set(null);
    this.submitting.set(true);

    // AC-38 & AC-49: Admin Playground sends include_diagnostics: true without entitlement gating
    // and wraps Create Track in LoadingOverlayService.track(...).
    this.loadingOverlay
      .track(
        this.api.createRoute({
          request_id: generateUuidV4(),
          start_lat: start.lat,
          start_lng: start.lng,
          end_lat: end.lat,
          end_lng: end.lng,
          include_diagnostics: true,
        }),
      )
      .pipe(
        takeUntilDestroyed(this.destroyRef),
        finalize(() => this.submitting.set(false)),
      )
      .subscribe({
        next: (response) => {
          this.routeResponse.set(response);
          const allPoints = response.segments.flatMap((seg) => seg.points);
          const bounds = computeBoundsForCoordinates(allPoints);
          if (bounds) {
            this.mapRef()?.fitBounds(bounds);
          }
        },
        error: (err: unknown) => {
          this.error.set(this.apiError.getNormalizedError(err));
        },
      });
  }

  clearAll(): void {
    this.startPoint.set(null);
    this.endPoint.set(null);
    this.routeResponse.set(null);
    this.error.set(null);
    this.coordValidationError.set(false);
    this.coordForm.setValue({
      startLat: '',
      startLng: '',
      endLat: '',
      endLng: '',
    });
  }

  branchKey(branch: RouteDiagnosticsSchema['branch']): string {
    return `admin.playground.diagnostics.branches.${branch}`;
  }

  costModeKey(costMode: RouteDiagnosticsSchema['cost_mode']): string {
    return `admin.playground.diagnostics.costModes.${costMode}`;
  }

  formatNumber(value: number): string {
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
