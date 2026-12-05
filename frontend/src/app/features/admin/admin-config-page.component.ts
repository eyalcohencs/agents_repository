import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  OnInit,
  inject,
  signal,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import {
  AbstractControl,
  FormControl,
  FormGroup,
  ReactiveFormsModule,
  type ValidationErrors,
  type ValidatorFn,
} from '@angular/forms';
import { finalize } from 'rxjs';
import {
  OnTrackApiClient,
  type AdminConfigResponse,
  type AdminConfigUpdateRequest,
} from '../../api-client';
import {
  ApiErrorService,
  I18nService,
  OtDirDirective,
  OtTranslatePipe,
  type NormalizedApiError,
  type TranslationParams,
} from '../../core';
import { OtFormFieldComponent } from '../../shared/ui';
import { registerAdminI18nScope, resolveAdminErrorKey } from './admin-i18n';

export type AdminConfigFieldKey = keyof AdminConfigUpdateRequest;

export interface AdminConfigFieldRule {
  readonly key: AdminConfigFieldKey;
  readonly integer: boolean;
  readonly min: number;
  readonly max: number;
  readonly exclusiveMin: boolean;
}

export const ADMIN_CONFIG_BOUNDS: Readonly<Record<AdminConfigFieldKey, AdminConfigFieldRule>> = {
  min_required_tracks: {
    key: 'min_required_tracks',
    integer: true,
    min: 1,
    max: 10000,
    exclusiveMin: false,
  },
  point_simplification_distance_m: {
    key: 'point_simplification_distance_m',
    integer: false,
    min: 0,
    max: 10000,
    exclusiveMin: true,
  },
  node_snap_radius_m: {
    key: 'node_snap_radius_m',
    integer: false,
    min: 0,
    max: 10000,
    exclusiveMin: true,
  },
  free_route_creations: {
    key: 'free_route_creations',
    integer: true,
    min: 0,
    max: 10000,
    exclusiveMin: false,
  },
  rejected_track_grace_period_hours: {
    key: 'rejected_track_grace_period_hours',
    integer: false,
    min: 0,
    max: 8760,
    exclusiveMin: false,
  },
};

export interface AdminConfigFieldErrorMessage {
  readonly key: string;
  readonly params?: TranslationParams;
}

type AdminConfigFormGroup = FormGroup<{
  min_required_tracks: FormControl<string>;
  point_simplification_distance_m: FormControl<string>;
  node_snap_radius_m: FormControl<string>;
  free_route_creations: FormControl<string>;
  rejected_track_grace_period_hours: FormControl<string>;
}>;

export function parseStrictFiniteNumber(raw: unknown): number | null {
  if (typeof raw === 'number') {
    return Number.isFinite(raw) ? raw : null;
  }
  if (typeof raw !== 'string') {
    return null;
  }
  const trimmed = raw.trim();
  if (trimmed.length === 0) {
    return null;
  }
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) ? parsed : null;
}

export function createAdminConfigValidator(rule: AdminConfigFieldRule): ValidatorFn {
  return (control: AbstractControl): ValidationErrors | null => {
    const raw: unknown = control.value;
    if (raw === null || raw === undefined) {
      return { required: true };
    }
    if (typeof raw === 'string' && raw.trim().length === 0) {
      return { required: true };
    }
    const parsed = parseStrictFiniteNumber(raw);
    if (parsed === null) {
      return { numeric: true };
    }
    if (rule.integer && !Number.isInteger(parsed)) {
      return { integer: true };
    }
    if (rule.exclusiveMin) {
      if (parsed <= rule.min) {
        return rule.min === 0 ? { positive: true } : { min: { min: rule.min } };
      }
    } else if (parsed < rule.min) {
      return { min: { min: rule.min } };
    }
    if (parsed > rule.max) {
      return { max: { max: rule.max } };
    }
    return null;
  };
}

@Component({
  selector: 'ot-admin-config-page',
  standalone: true,
  imports: [ReactiveFormsModule, OtDirDirective, OtTranslatePipe, OtFormFieldComponent],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <section class="ot-admin-config" otDir data-testid="admin-config-page">
      <header class="ot-admin-config__header">
        <h2 class="ot-admin-config__title">{{ 'admin.config.title' | otTranslate }}</h2>
        <p class="ot-admin-config__desc">{{ 'admin.config.description' | otTranslate }}</p>
      </header>

      @if (loading()) {
        <p class="ot-admin-config__loading" role="status" data-testid="config-loading">
          {{ 'admin.config.loading' | otTranslate }}
        </p>
      } @else {
        @if (loadError(); as err) {
          <div class="ot-alert ot-alert--error" role="alert" data-testid="config-load-error">
            <span>{{ errorKey(err) | otTranslate: errorParams(err) }}</span>
            <button
              type="button"
              class="ot-btn"
              data-testid="config-retry-btn"
              (click)="loadConfig()"
            >
              {{ 'admin.config.actions.retry' | otTranslate }}
            </button>
          </div>
        }

        @if (saveSuccess()) {
          <div class="ot-alert ot-alert--success" role="status" data-testid="config-save-success">
            {{ 'admin.config.feedback.saved' | otTranslate }}
          </div>
        }

        @if (saveError(); as err) {
          <div class="ot-alert ot-alert--error" role="alert" data-testid="config-save-error">
            {{ errorKey(err) | otTranslate: errorParams(err) }}
          </div>
        }

        @if (clientValidationBanner()) {
          <div
            class="ot-alert ot-alert--error"
            role="alert"
            data-testid="config-validation-banner"
          >
            {{ 'admin.config.feedback.validationFailed' | otTranslate }}
          </div>
        }

        <form
          class="ot-card ot-admin-config__form"
          [formGroup]="form"
          (ngSubmit)="onSubmit()"
          novalidate
          data-testid="admin-config-form"
        >
          <div class="ot-admin-config__grid">
            @let minTracksErr = getFieldError('min_required_tracks');
            <ot-form-field
              fieldId="cfg-min-required-tracks"
              labelKey="admin.config.fields.minRequiredTracks.label"
              hintKey="admin.config.fields.minRequiredTracks.hint"
              [error]="minTracksErr ? (minTracksErr.key | otTranslate: minTracksErr.params) : undefined"
              [required]="true"
            >
              <input
                id="cfg-min-required-tracks"
                type="text"
                inputmode="numeric"
                class="ot-input"
                formControlName="min_required_tracks"
                [attr.aria-invalid]="!!minTracksErr"
                data-testid="input-min-required-tracks"
              />
            </ot-form-field>

            @let simplifyErr = getFieldError('point_simplification_distance_m');
            <ot-form-field
              fieldId="cfg-point-simplification"
              labelKey="admin.config.fields.pointSimplificationDistanceM.label"
              hintKey="admin.config.fields.pointSimplificationDistanceM.hint"
              [error]="simplifyErr ? (simplifyErr.key | otTranslate: simplifyErr.params) : undefined"
              [required]="true"
            >
              <input
                id="cfg-point-simplification"
                type="text"
                inputmode="decimal"
                class="ot-input"
                formControlName="point_simplification_distance_m"
                [attr.aria-invalid]="!!simplifyErr"
                data-testid="input-point-simplification-distance-m"
              />
            </ot-form-field>

            @let snapErr = getFieldError('node_snap_radius_m');
            <ot-form-field
              fieldId="cfg-node-snap-radius"
              labelKey="admin.config.fields.nodeSnapRadiusM.label"
              hintKey="admin.config.fields.nodeSnapRadiusM.hint"
              [error]="snapErr ? (snapErr.key | otTranslate: snapErr.params) : undefined"
              [required]="true"
            >
              <input
                id="cfg-node-snap-radius"
                type="text"
                inputmode="decimal"
                class="ot-input"
                formControlName="node_snap_radius_m"
                [attr.aria-invalid]="!!snapErr"
                data-testid="input-node-snap-radius-m"
              />
            </ot-form-field>

            @let freeRoutesErr = getFieldError('free_route_creations');
            <ot-form-field
              fieldId="cfg-free-route-creations"
              labelKey="admin.config.fields.freeRouteCreations.label"
              hintKey="admin.config.fields.freeRouteCreations.hint"
              [error]="freeRoutesErr ? (freeRoutesErr.key | otTranslate: freeRoutesErr.params) : undefined"
              [required]="true"
            >
              <input
                id="cfg-free-route-creations"
                type="text"
                inputmode="numeric"
                class="ot-input"
                formControlName="free_route_creations"
                [attr.aria-invalid]="!!freeRoutesErr"
                data-testid="input-free-route-creations"
              />
            </ot-form-field>

            @let graceErr = getFieldError('rejected_track_grace_period_hours');
            <ot-form-field
              fieldId="cfg-grace-period-hours"
              labelKey="admin.config.fields.rejectedTrackGracePeriodHours.label"
              hintKey="admin.config.fields.rejectedTrackGracePeriodHours.hint"
              [error]="graceErr ? (graceErr.key | otTranslate: graceErr.params) : undefined"
              [required]="true"
            >
              <input
                id="cfg-grace-period-hours"
                type="text"
                inputmode="decimal"
                class="ot-input"
                formControlName="rejected_track_grace_period_hours"
                [attr.aria-invalid]="!!graceErr"
                data-testid="input-rejected-track-grace-period-hours"
              />
            </ot-form-field>
          </div>

          <div class="ot-admin-config__actions">
            <button
              type="submit"
              class="ot-btn ot-btn-primary"
              [disabled]="saving() || !savedConfig()"
              data-testid="config-save-btn"
            >
              @if (saving()) {
                {{ 'admin.config.actions.saving' | otTranslate }}
              } @else {
                {{ 'admin.config.actions.save' | otTranslate }}
              }
            </button>

            <button
              type="button"
              class="ot-btn"
              [disabled]="saving() || !savedConfig()"
              data-testid="config-reset-btn"
              (click)="resetToSaved()"
            >
              {{ 'admin.config.actions.reset' | otTranslate }}
            </button>
          </div>

          @if (savedConfig(); as cfg) {
            @if (cfg.updated_at || (cfg.updated_by !== null && cfg.updated_by !== undefined)) {
              <footer class="ot-admin-config__meta" data-testid="config-meta">
                @if (cfg.updated_at) {
                  <span>
                    {{ 'admin.config.meta.lastUpdated' | otTranslate: { timestamp: cfg.updated_at } }}
                  </span>
                }
                @if (cfg.updated_by !== null && cfg.updated_by !== undefined) {
                  <span>
                    {{ 'admin.config.meta.updatedBy' | otTranslate: { userId: cfg.updated_by } }}
                  </span>
                }
              </footer>
            }
          }
        </form>
      }
    </section>
  `,
  styles: [
    `
      .ot-admin-config {
        display: flex;
        flex-direction: column;
        gap: var(--ot-space-4, 1rem);
        text-align: start;
      }

      .ot-admin-config__title {
        margin: 0;
        font-size: 1.25rem;
        font-weight: 700;
        color: var(--ot-color-text, #0f172a);
      }

      .ot-admin-config__desc {
        margin-block-start: var(--ot-space-1, 0.25rem);
        margin-block-end: 0;
        font-size: 0.9375rem;
        color: var(--ot-color-text-muted, #475569);
      }

      .ot-admin-config__loading {
        margin: 0;
        color: var(--ot-color-text-muted, #475569);
      }

      .ot-admin-config__form {
        display: flex;
        flex-direction: column;
        gap: var(--ot-space-4, 1rem);
      }

      .ot-admin-config__grid {
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(16rem, 1fr));
        gap: var(--ot-space-4, 1rem);
      }

      .ot-input {
        inline-size: 100%;
        min-block-size: var(--ot-touch-target-min, 2.75rem);
        padding-block: var(--ot-space-2, 0.5rem);
        padding-inline: var(--ot-space-3, 0.75rem);
        border: 1px solid var(--ot-color-border, #cbd5e1);
        border-radius: var(--ot-radius-sm, 0.375rem);
        background-color: var(--ot-color-surface, #ffffff);
        color: var(--ot-color-text, #0f172a);
        font-size: 0.9375rem;
        box-sizing: border-box;
      }

      .ot-input:focus-visible {
        outline: 2px solid var(--ot-color-primary, #1b5e20);
        outline-offset: 1px;
      }

      .ot-admin-config__actions {
        display: flex;
        flex-wrap: wrap;
        gap: var(--ot-space-2, 0.5rem);
      }

      .ot-admin-config__meta {
        display: flex;
        flex-wrap: wrap;
        gap: var(--ot-space-4, 1rem);
        padding-block-start: var(--ot-space-3, 0.75rem);
        border-block-start: 1px solid var(--ot-color-border, #cbd5e1);
        font-size: 0.8125rem;
        color: var(--ot-color-text-muted, #475569);
      }

      .ot-alert {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: space-between;
        gap: var(--ot-space-2, 0.5rem);
        padding-block: var(--ot-space-3, 0.75rem);
        padding-inline: var(--ot-space-4, 1rem);
        border-radius: var(--ot-radius-sm, 0.375rem);
        font-size: 0.9375rem;
      }

      .ot-alert--success {
        background-color: #ecfdf5;
        border: 1px solid #86efac;
        color: #166534;
      }

      .ot-alert--error {
        background-color: #fef2f2;
        border: 1px solid #fca5a5;
        color: var(--ot-color-danger, #b91c1c);
      }
    `,
  ],
})
export class AdminConfigPageComponent implements OnInit {
  private readonly api = inject(OnTrackApiClient);
  private readonly apiError = inject(ApiErrorService);
  private readonly i18n = inject(I18nService);
  private readonly destroyRef = inject(DestroyRef);

  readonly loading = signal<boolean>(true);
  readonly saving = signal<boolean>(false);
  readonly savedConfig = signal<AdminConfigResponse | null>(null);
  readonly loadError = signal<NormalizedApiError | null>(null);
  readonly saveError = signal<NormalizedApiError | null>(null);
  readonly saveSuccess = signal<boolean>(false);
  readonly clientValidationBanner = signal<boolean>(false);
  readonly submitAttempted = signal<boolean>(false);

  readonly form: AdminConfigFormGroup = new FormGroup({
    min_required_tracks: new FormControl<string>('', {
      nonNullable: true,
      validators: [createAdminConfigValidator(ADMIN_CONFIG_BOUNDS.min_required_tracks)],
    }),
    point_simplification_distance_m: new FormControl<string>('', {
      nonNullable: true,
      validators: [createAdminConfigValidator(ADMIN_CONFIG_BOUNDS.point_simplification_distance_m)],
    }),
    node_snap_radius_m: new FormControl<string>('', {
      nonNullable: true,
      validators: [createAdminConfigValidator(ADMIN_CONFIG_BOUNDS.node_snap_radius_m)],
    }),
    free_route_creations: new FormControl<string>('', {
      nonNullable: true,
      validators: [createAdminConfigValidator(ADMIN_CONFIG_BOUNDS.free_route_creations)],
    }),
    rejected_track_grace_period_hours: new FormControl<string>('', {
      nonNullable: true,
      validators: [createAdminConfigValidator(ADMIN_CONFIG_BOUNDS.rejected_track_grace_period_hours)],
    }),
  });

  constructor() {
    registerAdminI18nScope(this.i18n);
  }

  ngOnInit(): void {
    this.loadConfig();
  }

  loadConfig(): void {
    this.loading.set(true);
    this.loadError.set(null);
    this.saveSuccess.set(false);
    this.saveError.set(null);

    this.api
      .getAdminConfig()
      .pipe(
        takeUntilDestroyed(this.destroyRef),
        finalize(() => this.loading.set(false)),
      )
      .subscribe({
        next: (config) => {
          this.savedConfig.set(config);
          this.patchFormFromConfig(config);
        },
        error: (err: unknown) => {
          this.loadError.set(this.apiError.getNormalizedError(err));
        },
      });
  }

  resetToSaved(): void {
    const saved = this.savedConfig();
    if (!saved) {
      return;
    }
    this.patchFormFromConfig(saved);
    this.saveSuccess.set(false);
    this.saveError.set(null);
    this.clientValidationBanner.set(false);
    this.submitAttempted.set(false);
  }

  onSubmit(): void {
    if (this.saving() || !this.savedConfig()) {
      return;
    }

    this.submitAttempted.set(true);
    this.form.markAllAsTouched();
    this.saveSuccess.set(false);
    this.saveError.set(null);

    if (this.form.invalid) {
      this.clientValidationBanner.set(true);
      return;
    }

    const payload = this.buildPayload();
    if (!payload) {
      this.clientValidationBanner.set(true);
      return;
    }

    this.clientValidationBanner.set(false);
    this.saving.set(true);

    // AC-49: Admin configuration save MUST NOT trigger the global loading overlay.
    this.api
      .updateAdminConfig(payload)
      .pipe(
        takeUntilDestroyed(this.destroyRef),
        finalize(() => this.saving.set(false)),
      )
      .subscribe({
        next: (updated) => {
          this.savedConfig.set(updated);
          this.patchFormFromConfig(updated);
          this.submitAttempted.set(false);
          this.saveSuccess.set(true);
        },
        error: (err: unknown) => {
          // Preserve savedConfig intact on server validation/transport failure (AC-47).
          this.saveError.set(this.apiError.getNormalizedError(err));
        },
      });
  }

  getFieldError(field: AdminConfigFieldKey): AdminConfigFieldErrorMessage | null {
    const control = this.form.controls[field];
    if (!control.errors || (!control.touched && !control.dirty && !this.submitAttempted())) {
      return null;
    }
    const errors = control.errors;
    if (errors['required']) {
      return { key: 'admin.config.validation.required' };
    }
    if (errors['numeric']) {
      return { key: 'admin.config.validation.numeric' };
    }
    if (errors['integer']) {
      return { key: 'admin.config.validation.integer' };
    }
    if (errors['positive']) {
      return { key: 'admin.config.validation.positive' };
    }
    if (errors['min']) {
      return {
        key: 'admin.config.validation.min',
        params: { min: ADMIN_CONFIG_BOUNDS[field].min },
      };
    }
    if (errors['max']) {
      return {
        key: 'admin.config.validation.max',
        params: { max: ADMIN_CONFIG_BOUNDS[field].max },
      };
    }
    return { key: 'admin.config.validation.numeric' };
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

  private patchFormFromConfig(config: AdminConfigResponse): void {
    this.form.reset({
      min_required_tracks: String(config.min_required_tracks),
      point_simplification_distance_m: String(config.point_simplification_distance_m),
      node_snap_radius_m: String(config.node_snap_radius_m),
      free_route_creations: String(config.free_route_creations),
      rejected_track_grace_period_hours: String(config.rejected_track_grace_period_hours),
    });
  }

  private buildPayload(): AdminConfigUpdateRequest | null {
    const raw = this.form.getRawValue();
    const minRequired = parseStrictFiniteNumber(raw.min_required_tracks);
    const pointSimplification = parseStrictFiniteNumber(raw.point_simplification_distance_m);
    const nodeSnapRadius = parseStrictFiniteNumber(raw.node_snap_radius_m);
    const freeRouteCreations = parseStrictFiniteNumber(raw.free_route_creations);
    const gracePeriodHours = parseStrictFiniteNumber(raw.rejected_track_grace_period_hours);

    if (
      minRequired === null ||
      pointSimplification === null ||
      nodeSnapRadius === null ||
      freeRouteCreations === null ||
      gracePeriodHours === null
    ) {
      return null;
    }

    return {
      min_required_tracks: minRequired,
      point_simplification_distance_m: pointSimplification,
      node_snap_radius_m: nodeSnapRadius,
      free_route_creations: freeRouteCreations,
      rejected_track_grace_period_hours: gracePeriodHours,
    };
  }
}
