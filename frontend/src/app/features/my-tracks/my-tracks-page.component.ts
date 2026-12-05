import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  InjectionToken,
  type OnInit,
  computed,
  inject,
  signal,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { ActivatedRoute, Router } from '@angular/router';
import { type Subscription, catchError, of, switchMap, timer } from 'rxjs';
import {
  OnTrackApiClient,
  type ContributionLevelInfo,
  type DifficultyLevel,
  type EntitlementResponse,
  type MyUploadItemSchema,
  type MyUploadsResponse,
  type RejectionCode,
  type UploadConfirmResponse,
  type UploadStatus,
} from '../../api-client';
import {
  ApiErrorService,
  AuthStateService,
  I18nService,
  OtDirDirective,
  OtTranslatePipe,
} from '../../core';
import {
  difficultyColor,
  difficultyLevelToI18nKey,
  rejectionCodeToI18nKey,
} from '../../shared/contracts';
import { OtComingSoonComponent, OtContributionBadgeComponent } from '../../shared/ui';
import { UploadModalComponent, registerUploadI18nScope } from '../upload';

export const MY_TRACKS_POLL_INTERVAL_MS = new InjectionToken<number>('MY_TRACKS_POLL_INTERVAL_MS', {
  providedIn: 'root',
  factory: () => 4500,
});

interface LocalizedErrorState {
  readonly code: string;
  readonly i18nKey: string;
  readonly retryAfterSeconds: number | null;
}

const IN_FLIGHT_STATUSES: ReadonlySet<UploadStatus> = new Set([
  'PENDING',
  'PROCESSING',
  'RETRY',
]);

export function isUploadInFlight(status: UploadStatus): boolean {
  return IN_FLIGHT_STATUSES.has(status);
}

@Component({
  selector: 'ot-my-tracks-page',
  standalone: true,
  imports: [
    OtDirDirective,
    OtTranslatePipe,
    OtContributionBadgeComponent,
    OtComingSoonComponent,
    UploadModalComponent,
  ],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <section class="ot-my-tracks" otDir data-testid="my-tracks-page">
      <header class="ot-my-tracks__header">
        <div class="ot-my-tracks__heading">
          <h1 class="ot-my-tracks__title">{{ 'upload.myTracks.title' | otTranslate }}</h1>
          <p class="ot-my-tracks__subtitle">{{ 'upload.myTracks.subtitle' | otTranslate }}</p>
        </div>

        <div class="ot-my-tracks__actions ot-row">
          <button
            type="button"
            class="ot-btn ot-btn-primary"
            (click)="openUploadModal()"
            data-testid="upload-track-cta"
          >
            {{ 'upload.myTracks.uploadCta' | otTranslate }}
          </button>
          <button
            type="button"
            class="ot-btn"
            [disabled]="loading()"
            (click)="refreshUploads()"
            data-testid="refresh-tracks-btn"
          >
            {{ 'upload.myTracks.refreshButton' | otTranslate }}
          </button>
        </div>
      </header>

      @if (acceptedFilename(); as filename) {
        <div
          class="ot-my-tracks__banner ot-my-tracks__banner--success"
          role="status"
          aria-live="polite"
          data-testid="upload-accepted-banner"
        >
          <span class="ot-my-tracks__banner-text">
            {{ 'upload.myTracks.acceptedSuccessPrefix' | otTranslate }}
            <bdi dir="ltr" class="ot-my-tracks__filename">{{ filename }}</bdi>
          </span>
          <button
            type="button"
            class="ot-my-tracks__dismiss"
            [attr.aria-label]="'shared.dialog.close' | otTranslate"
            (click)="dismissAcceptedBanner()"
          >
            &times;
          </button>
        </div>
      }

      <div class="ot-my-tracks__summary-grid">
        <article class="ot-card ot-stack ot-my-tracks__card" data-testid="contribution-level-card">
          <h2 class="ot-my-tracks__card-title">
            {{ 'upload.myTracks.contributionHeading' | otTranslate }}
          </h2>
          @if (contributionLevel(); as level) {
            <ot-contribution-badge
              [contributionLevel]="level"
              [showProgress]="true"
              [compact]="false"
              data-testid="my-tracks-contribution-badge"
            />
            @if (level.badge_key === 'trail_master') {
              <p class="ot-my-tracks__muted" data-testid="trail-master-note">
                {{ 'upload.myTracks.maxLevelNote' | otTranslate }}
              </p>
            }
          }
        </article>

        <article class="ot-card ot-stack ot-my-tracks__card" data-testid="entitlement-summary-card">
          <h2 class="ot-my-tracks__card-title">
            {{ 'upload.myTracks.entitlementHeading' | otTranslate }}
          </h2>
          @if (entitlement(); as ent) {
            <div class="ot-my-tracks__entitlement-state">
              @if (ent.admin_exempt) {
                <span
                  class="ot-my-tracks__pill ot-my-tracks__pill--active"
                  data-testid="entitlement-status-pill"
                >
                  {{ 'upload.myTracks.entitlementAdminExempt' | otTranslate }}
                </span>
              } @else if (ent.allowed) {
                <span
                  class="ot-my-tracks__pill ot-my-tracks__pill--active"
                  data-testid="entitlement-status-pill"
                >
                  {{ 'upload.myTracks.entitlementEligible' | otTranslate }}
                </span>
              } @else {
                <span
                  class="ot-my-tracks__pill ot-my-tracks__pill--locked"
                  data-testid="entitlement-status-pill"
                >
                  {{ 'upload.myTracks.entitlementLocked' | otTranslate }}
                </span>
              }
            </div>

            <ul class="ot-my-tracks__metrics">
              <li data-testid="qualifying-progress">
                {{
                  'upload.myTracks.qualifyingProgress'
                    | otTranslate
                      : { count: ent.qualifying_count, required: ent.min_required_tracks }
                }}
              </li>
              @if (ent.free_allowance_limit > 0 || ent.free_allowance_remaining > 0) {
                <li data-testid="free-allowance-summary">
                  {{
                    'upload.myTracks.freeAllowanceSummary'
                      | otTranslate
                        : {
                            remaining: ent.free_allowance_remaining,
                            limit: ent.free_allowance_limit,
                          }
                  }}
                </li>
              }
              @if (ent.grace_until; as graceUntil) {
                <li class="ot-my-tracks__grace" data-testid="grace-period-summary">
                  {{
                    'upload.myTracks.gracePeriodSummary'
                      | otTranslate: { until: formatDateTime(graceUntil) }
                  }}
                </li>
              }
            </ul>
          }
        </article>
      </div>

      <section class="ot-card ot-stack ot-my-tracks__coming-soon" data-testid="my-routes-coming-soon">
        <h2 class="ot-my-tracks__card-title">
          {{ 'upload.myTracks.comingSoonHeading' | otTranslate }}
        </h2>
        <ot-coming-soon featureKey="my_routes" />
      </section>

      <section class="ot-card ot-stack ot-my-tracks__submissions" data-testid="submissions-section">
        <div class="ot-my-tracks__submissions-header">
          <h2 class="ot-my-tracks__card-title">
            {{ 'upload.myTracks.submissionsHeading' | otTranslate }}
          </h2>
          @if (pollingActive()) {
            <span
              class="ot-my-tracks__polling"
              role="status"
              aria-live="polite"
              data-testid="polling-indicator"
            >
              {{ 'upload.myTracks.pollingNotice' | otTranslate }}
            </span>
          }
        </div>

        @if (loadError(); as err) {
          <div
            class="ot-my-tracks__banner ot-my-tracks__banner--error"
            role="alert"
            data-testid="my-tracks-load-error"
          >
            <span>
              {{
                err.i18nKey
                  | otTranslate
                    : (err.retryAfterSeconds ? { seconds: err.retryAfterSeconds } : undefined)
              }}
            </span>
            <button
              type="button"
              class="ot-btn"
              (click)="refreshUploads()"
              data-testid="retry-load-tracks-btn"
            >
              {{ 'upload.myTracks.retryLoadButton' | otTranslate }}
            </button>
          </div>
        }

        @if (loading() && !hasLoadedOnce()) {
          <p class="ot-my-tracks__muted" role="status" aria-live="polite" data-testid="loading-state">
            {{ 'upload.myTracks.loading' | otTranslate }}
          </p>
        } @else if (!loadError() && uploads().length === 0) {
          <div class="ot-stack ot-my-tracks__empty" data-testid="empty-tracks-state">
            <h3 class="ot-my-tracks__card-title">
              {{ 'upload.myTracks.emptyTitle' | otTranslate }}
            </h3>
            <p class="ot-my-tracks__muted">
              {{ 'upload.myTracks.emptyDescription' | otTranslate }}
            </p>
            <button
              type="button"
              class="ot-btn ot-btn-primary"
              (click)="openUploadModal()"
              data-testid="empty-upload-cta"
            >
              {{ 'upload.myTracks.uploadCta' | otTranslate }}
            </button>
          </div>
        } @else if (uploads().length > 0) {
          <ul class="ot-stack ot-my-tracks__list" data-testid="uploads-list">
            @for (item of uploads(); track item.upload_id) {
              <li
                class="ot-my-tracks__item"
                [attr.data-upload-id]="item.upload_id"
                [attr.data-status]="item.status"
              >
                <div class="ot-my-tracks__item-main">
                  <div class="ot-my-tracks__item-file">
                    <span class="ot-my-tracks__field-label">
                      {{ 'upload.myTracks.columns.filename' | otTranslate }}
                    </span>
                    <bdi dir="ltr" class="ot-my-tracks__filename" data-testid="upload-item-filename">
                      {{ item.filename }}
                    </bdi>
                  </div>

                  <div class="ot-row ot-my-tracks__item-meta">
                    <span class="ot-my-tracks__date" data-testid="upload-item-date">
                      {{ formatDateTime(item.submitted_at) }}
                    </span>

                    <span
                      class="ot-my-tracks__pill"
                      [class]="statusPillClass(item.status)"
                      data-testid="upload-item-status"
                    >
                      {{ statusI18nKey(item.status) | otTranslate }}
                    </span>

                    <span
                      class="ot-my-tracks__pill ot-my-tracks__pill--credit"
                      [attr.data-credit-state]="item.credit_state"
                      data-testid="upload-item-credit"
                    >
                      {{ creditStateI18nKey(item.credit_state) | otTranslate }}
                    </span>

                    <span class="ot-my-tracks__difficulty" data-testid="upload-item-difficulty">
                      @if (item.overall_difficulty; as diff) {
                        <span
                          class="ot-my-tracks__swatch"
                          [style.background-color]="colorForLevel(diff)"
                          aria-hidden="true"
                        ></span>
                        <span>{{ difficultyLevelKey(diff) | otTranslate }}</span>
                      } @else {
                        <span>{{ 'upload.myTracks.noDifficulty' | otTranslate }}</span>
                      }
                    </span>
                  </div>
                </div>

                @if (item.status === 'REJECTED') {
                  <p
                    class="ot-my-tracks__notice ot-my-tracks__notice--rejected"
                    data-testid="upload-item-rejection"
                  >
                    {{ rejectionReasonKey(item.rejection_code) | otTranslate }}
                  </p>
                } @else if (item.status === 'TECHNICAL_FAILED') {
                  <p
                    class="ot-my-tracks__notice ot-my-tracks__notice--technical"
                    data-testid="upload-item-technical-delay"
                  >
                    {{ 'upload.myTracks.technicalDelayMessage' | otTranslate }}
                  </p>
                } @else if (isInFlight(item.status)) {
                  <p
                    class="ot-my-tracks__notice ot-my-tracks__notice--pending"
                    data-testid="upload-item-processing"
                  >
                    {{ 'upload.myTracks.processingMessage' | otTranslate }}
                  </p>
                }
              </li>
            }
          </ul>
        }
      </section>

      <ot-upload-modal
        [open]="uploadModalOpen()"
        (closed)="closeUploadModal()"
        (confirmed)="onUploadConfirmed($event)"
      />
    </section>
  `,
  styles: [
    `
      .ot-my-tracks { inline-size: 100%; max-inline-size: 72rem; margin-inline: auto; padding-block: 1.5rem; padding-inline: 1rem; display: flex; flex-direction: column; gap: 1.25rem; text-align: start; box-sizing: border-box; }
      .ot-my-tracks__header, .ot-my-tracks__submissions-header, .ot-my-tracks__banner, .ot-my-tracks__item-main { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 0.75rem; }
      .ot-my-tracks__header { align-items: flex-start; }
      .ot-my-tracks__title { margin: 0; font-size: 1.5rem; font-weight: 700; }
      .ot-my-tracks__subtitle, .ot-my-tracks__muted { margin: 0; font-size: 0.9375rem; color: var(--ot-color-text-muted); }
      .ot-my-tracks__summary-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 1rem; }
      .ot-my-tracks__card-title { margin: 0; font-size: 1.0625rem; font-weight: 600; }
      .ot-my-tracks__metrics { margin: 0; padding-inline-start: 1.25rem; display: flex; flex-direction: column; gap: 0.375rem; font-size: 0.9375rem; }
      .ot-my-tracks__grace { color: var(--ot-color-warning); font-weight: 500; }
      .ot-my-tracks__banner { padding-block: 0.75rem; padding-inline: 1rem; border-radius: var(--ot-radius-md); font-size: 0.9375rem; }
      .ot-my-tracks__banner--success { background: #ecfdf5; border: 1px solid #a7f3d0; color: #065f46; }
      .ot-my-tracks__banner--error { background: #fef2f2; border: 1px solid #fecaca; color: var(--ot-color-danger); }
      .ot-my-tracks__dismiss { border: 0; background: transparent; color: inherit; font-size: 1.25rem; min-inline-size: 2rem; min-block-size: 2rem; cursor: pointer; }
      .ot-my-tracks__empty { align-items: flex-start; padding-block: 1.5rem; }
      .ot-my-tracks__list { list-style: none; margin: 0; padding: 0; }
      .ot-my-tracks__item { display: flex; flex-direction: column; gap: 0.5rem; padding-block: 0.875rem; padding-inline: 1rem; border: 1px solid var(--ot-color-border); border-radius: var(--ot-radius-md); background: var(--ot-color-bg); }
      .ot-my-tracks__item-file { display: flex; flex-direction: column; gap: 0.125rem; min-inline-size: 0; }
      .ot-my-tracks__field-label, .ot-my-tracks__date { font-size: 0.8125rem; color: var(--ot-color-text-muted); }
      .ot-my-tracks__filename { font-weight: 600; overflow-wrap: anywhere; }
      .ot-my-tracks__pill, .ot-my-tracks__polling { display: inline-flex; align-items: center; padding-block: 0.1875rem; padding-inline: 0.625rem; border-radius: 999px; font-size: 0.8125rem; font-weight: 600; }
      .ot-my-tracks__pill--active { background: #ecfdf5; color: #065f46; }
      .ot-my-tracks__pill--pending, .ot-my-tracks__polling, .ot-my-tracks__notice--pending { background: #eff6ff; color: #1e40af; }
      .ot-my-tracks__pill--rejected, .ot-my-tracks__pill--locked, .ot-my-tracks__notice--rejected { background: #fef2f2; color: #991b1b; }
      .ot-my-tracks__pill--failed, .ot-my-tracks__notice--technical { background: #fef3c7; color: #92400e; }
      .ot-my-tracks__pill--credit { background: var(--ot-color-surface-subtle); color: var(--ot-color-text); border: 1px solid var(--ot-color-border); }
      .ot-my-tracks__difficulty { display: inline-flex; align-items: center; gap: 0.375rem; font-size: 0.8125rem; }
      .ot-my-tracks__swatch { inline-size: 0.625rem; block-size: 0.625rem; border-radius: 999px; flex-shrink: 0; }
      .ot-my-tracks__notice { margin: 0; padding-block: 0.5rem; padding-inline: 0.75rem; border-radius: var(--ot-radius-sm); font-size: 0.875rem; }
      @media (max-width: 768px) { .ot-my-tracks__summary-grid { grid-template-columns: 1fr; } }
    `,
  ],
})
export class MyTracksPageComponent implements OnInit {
  private readonly api = inject(OnTrackApiClient);
  private readonly apiError = inject(ApiErrorService);
  private readonly authState = inject(AuthStateService);
  private readonly i18n = inject(I18nService);
  private readonly route = inject(ActivatedRoute);
  private readonly router = inject(Router);
  private readonly destroyRef = inject(DestroyRef);
  private readonly pollIntervalMs = inject(MY_TRACKS_POLL_INTERVAL_MS);

  private readonly uploadsSignal = signal<readonly MyUploadItemSchema[]>([]);
  private readonly entitlementSignal = signal<EntitlementResponse | null>(null);
  private readonly contributionLevelSignal = signal<ContributionLevelInfo | null>(
    this.authState.contributionLevel(),
  );
  private readonly loadingSignal = signal<boolean>(false);
  private readonly hasLoadedOnceSignal = signal<boolean>(false);
  private readonly loadErrorSignal = signal<LocalizedErrorState | null>(null);
  private readonly uploadModalOpenSignal = signal<boolean>(false);
  private readonly pollingActiveSignal = signal<boolean>(false);
  private readonly acceptedFilenameSignal = signal<string | null>(null);

  private activeLoadSub: Subscription | null = null;
  private pollingSub: Subscription | null = null;

  readonly uploads = this.uploadsSignal.asReadonly();
  readonly entitlement = this.entitlementSignal.asReadonly();
  readonly contributionLevel = this.contributionLevelSignal.asReadonly();
  readonly loading = this.loadingSignal.asReadonly();
  readonly hasLoadedOnce = this.hasLoadedOnceSignal.asReadonly();
  readonly loadError = this.loadErrorSignal.asReadonly();
  readonly uploadModalOpen = this.uploadModalOpenSignal.asReadonly();
  readonly pollingActive = this.pollingActiveSignal.asReadonly();
  readonly acceptedFilename = this.acceptedFilenameSignal.asReadonly();

  readonly hasInFlightUploads = computed<boolean>(() =>
    this.uploadsSignal().some((item) => isUploadInFlight(item.status)),
  );

  constructor() {
    registerUploadI18nScope(this.i18n);

    this.destroyRef.onDestroy(() => {
      this.activeLoadSub?.unsubscribe();
      this.stopPolling();
    });
  }

  ngOnInit(): void {
    this.route.queryParamMap.pipe(takeUntilDestroyed(this.destroyRef)).subscribe((params) => {
      if (params.get('upload') === '1') {
        this.uploadModalOpenSignal.set(true);
        void this.router.navigate([], {
          relativeTo: this.route,
          queryParams: { upload: null },
          queryParamsHandling: 'merge',
          replaceUrl: true,
        });
      }
    });

    this.loadUploads(true);
  }

  openUploadModal(): void {
    this.uploadModalOpenSignal.set(true);
  }

  closeUploadModal(): void {
    this.uploadModalOpenSignal.set(false);
  }

  dismissAcceptedBanner(): void {
    this.acceptedFilenameSignal.set(null);
  }

  refreshUploads(): void {
    this.loadUploads(false);
  }

  onUploadConfirmed(response: UploadConfirmResponse): void {
    this.entitlementSignal.set(response.entitlement);
    this.contributionLevelSignal.set(response.entitlement.contribution_level);
    this.authState.updateContributionLevel(response.entitlement.contribution_level);
    this.acceptedFilenameSignal.set(response.filename);

    if (isUploadInFlight(response.status)) {
      this.startPolling();
    }

    this.loadUploads(false);
  }

  isInFlight(status: UploadStatus): boolean {
    return isUploadInFlight(status);
  }

  statusI18nKey(status: UploadStatus): string {
    return `upload.status.${status}`;
  }

  creditStateI18nKey(creditState: MyUploadItemSchema['credit_state']): string {
    return `upload.creditState.${creditState}`;
  }

  statusPillClass(status: UploadStatus): string {
    switch (status) {
      case 'ACTIVE':
        return 'ot-my-tracks__pill ot-my-tracks__pill--active';
      case 'REJECTED':
        return 'ot-my-tracks__pill ot-my-tracks__pill--rejected';
      case 'TECHNICAL_FAILED':
        return 'ot-my-tracks__pill ot-my-tracks__pill--failed';
      default:
        return 'ot-my-tracks__pill ot-my-tracks__pill--pending';
    }
  }

  rejectionReasonKey(code: RejectionCode | null | undefined): string {
    if (!code) {
      return 'upload.rejections.UNKNOWN';
    }
    const candidate = rejectionCodeToI18nKey(code);
    return this.i18n.hasKey(candidate) ? candidate : 'upload.rejections.UNKNOWN';
  }

  colorForLevel(level: DifficultyLevel): string {
    return difficultyColor(level);
  }

  difficultyLevelKey(level: DifficultyLevel): string {
    return difficultyLevelToI18nKey(level);
  }

  formatDateTime(isoString: string): string {
    const lang = this.i18n.language();
    const date = new Date(isoString);
    if (Number.isNaN(date.getTime())) {
      return isoString;
    }
    const locale = lang === 'he' ? 'he-IL' : 'en-US';
    try {
      return new Intl.DateTimeFormat(locale, {
        dateStyle: 'medium',
        timeStyle: 'short',
      }).format(date);
    } catch {
      return isoString;
    }
  }

  private loadUploads(isInitial: boolean): void {
    this.loadingSignal.set(true);
    if (isInitial) {
      this.loadErrorSignal.set(null);
    }

    this.activeLoadSub?.unsubscribe();
    this.activeLoadSub = this.api.getMyUploads().subscribe({
      next: (response) => {
        this.loadingSignal.set(false);
        this.hasLoadedOnceSignal.set(true);
        this.loadErrorSignal.set(null);
        this.applyUploadsResponse(response);
      },
      error: (err: unknown) => {
        this.loadingSignal.set(false);
        this.hasLoadedOnceSignal.set(true);
        const normalized = this.apiError.getNormalizedError(err);
        const key = this.i18n.hasKey(normalized.i18nKey)
          ? normalized.i18nKey
          : 'shared.errors.INTERNAL_ERROR';
        this.loadErrorSignal.set({
          code: normalized.code,
          i18nKey: key,
          retryAfterSeconds: normalized.retryAfterSeconds,
        });
      },
    });
  }

  private applyUploadsResponse(response: MyUploadsResponse): void {
    const nonDraftUploads = response.uploads.filter((item) => item.status !== 'DRAFT');
    this.uploadsSignal.set(nonDraftUploads);
    this.entitlementSignal.set(response.entitlement);
    this.contributionLevelSignal.set(response.contribution_level);
    this.authState.updateContributionLevel(response.contribution_level);

    if (nonDraftUploads.some((item) => isUploadInFlight(item.status))) {
      this.startPolling();
    } else {
      this.stopPolling();
    }
  }

  private startPolling(): void {
    if (this.pollingSub !== null) {
      return;
    }

    this.pollingActiveSignal.set(true);
    this.pollingSub = timer(this.pollIntervalMs, this.pollIntervalMs)
      .pipe(switchMap(() => this.api.getMyUploads().pipe(catchError(() => of(null)))))
      .subscribe((response) => {
        if (response) {
          this.applyUploadsResponse(response);
        }
      });
  }

  private stopPolling(): void {
    if (this.pollingSub !== null) {
      this.pollingSub.unsubscribe();
      this.pollingSub = null;
    }
    this.pollingActiveSignal.set(false);
  }
}
