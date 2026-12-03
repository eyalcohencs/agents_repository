import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  computed,
  effect,
  inject,
  input,
  output,
  signal,
} from '@angular/core';
import type { Subscription } from 'rxjs';
import {
  OnTrackApiClient,
  type DifficultyLevel,
  type EdgeRatingResponse,
} from '../../api-client';
import { ApiErrorService, I18nService, OtTranslatePipe } from '../../core';
import {
  difficultyColor,
  difficultyLevelToI18nKey,
  type EdgeRatingSubmittedEvent,
} from '../../shared/contracts';
import { OtDialogComponent } from '../../shared/ui';
import { registerMapI18nScope } from './map-i18n';

interface RatingErrorState {
  readonly i18nKey: string;
  readonly retryAfterSeconds: number | null;
}

const DIFFICULTY_CHOICES: readonly DifficultyLevel[] = [1, 2, 3];
const FALLBACK_ERROR_I18N_KEY = 'shared.errors.INTERNAL_ERROR';

@Component({
  selector: 'ot-edge-rating-dialog',
  standalone: true,
  imports: [OtDialogComponent, OtTranslatePipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <ot-dialog
      [open]="open()"
      titleKey="map.rating.dialogTitle"
      descriptionKey="map.rating.dialogDescription"
      [mobileFullScreen]="true"
      (closed)="handleClose()"
    >
      @if (edgeId() !== null) {
        <div class="ot-edge-rating" data-testid="edge-rating-content">
          <div class="ot-edge-rating__heading">
            <span
              class="ot-edge-rating__swatch"
              [style.background-color]="effectiveColor()"
              aria-hidden="true"
            ></span>
            <h3 class="ot-edge-rating__edge-id">
              {{ 'map.rating.edgeHeading' | otTranslate: { edgeId: edgeId() } }}
            </h3>
          </div>

          @if (loading()) {
            <p class="ot-edge-rating__status" role="status" aria-live="polite">
              {{ 'map.rating.loading' | otTranslate }}
            </p>
          }

          @if (loadError(); as err) {
            <div class="ot-edge-rating__alert ot-edge-rating__alert--error" role="alert">
              {{
                err.i18nKey
                  | otTranslate: (err.retryAfterSeconds ? { seconds: err.retryAfterSeconds } : undefined)
              }}
            </div>
          }

          @if (hasSummary()) {
            <dl class="ot-edge-rating__stats">
              <div class="ot-edge-rating__stat">
                <dt>{{ 'map.rating.effectiveDifficulty' | otTranslate }}</dt>
                <dd data-testid="effective-difficulty">
                  <span
                    class="ot-edge-rating__badge"
                    [style.background-color]="effectiveColor()"
                  >
                    {{
                      'map.rating.effectiveValue'
                        | otTranslate: { avg: formattedAvgDifficulty(), level: effectiveLevelLabel() }
                    }}
                  </span>
                </dd>
              </div>

              <div class="ot-edge-rating__stat">
                <dt>{{ 'map.rating.ownRating' | otTranslate }}</dt>
                <dd data-testid="own-rating">
                  @if (ownRatingLevel(); as ownLevel) {
                    {{ difficultyLevelKey(ownLevel) | otTranslate }}
                  } @else {
                    {{ 'map.rating.ownRatingNone' | otTranslate }}
                  }
                </dd>
              </div>
            </dl>

            <p class="ot-edge-rating__count" data-testid="report-count">
              @if (effectiveReportCount() > 0) {
                {{ 'map.rating.reportCount' | otTranslate: { count: effectiveReportCount() } }}
              } @else {
                {{ 'map.rating.reportCountZero' | otTranslate }}
              }
            </p>
          }

          <fieldset class="ot-edge-rating__fieldset" [disabled]="loading() || saving()">
            <legend class="ot-edge-rating__legend">
              {{ 'map.rating.selectDifficultyLabel' | otTranslate }}
            </legend>
            <div class="ot-edge-rating__choices" role="radiogroup">
              @for (level of difficultyChoices; track level) {
                <button
                  type="button"
                  role="radio"
                  class="ot-edge-rating__choice"
                  [class.ot-edge-rating__choice--selected]="selectedDifficulty() === level"
                  [attr.aria-checked]="selectedDifficulty() === level"
                  [attr.data-difficulty]="level"
                  (click)="selectDifficulty(level)"
                >
                  <span
                    class="ot-edge-rating__choice-swatch"
                    [style.background-color]="colorForLevel(level)"
                    aria-hidden="true"
                  ></span>
                  <span>{{ difficultyLevelKey(level) | otTranslate }}</span>
                </button>
              }
            </div>
          </fieldset>

          @if (saveError(); as err) {
            <div
              class="ot-edge-rating__alert ot-edge-rating__alert--error"
              role="alert"
              data-testid="rating-save-error"
            >
              {{
                err.i18nKey
                  | otTranslate: (err.retryAfterSeconds ? { seconds: err.retryAfterSeconds } : undefined)
              }}
            </div>
          }

          @if (saveSuccess()) {
            <div
              class="ot-edge-rating__alert ot-edge-rating__alert--success"
              role="status"
              aria-live="polite"
              data-testid="rating-save-success"
            >
              {{ 'map.rating.saveSuccess' | otTranslate }}
            </div>
          }

          <p class="ot-edge-rating__note">
            {{ 'map.rating.noCreditNote' | otTranslate }}
          </p>
        </div>
      }

      <div otDialogActions class="ot-edge-rating__actions">
        <button type="button" class="ot-edge-rating__btn" (click)="handleClose()">
          {{ 'shared.dialog.close' | otTranslate }}
        </button>
        <button
          type="button"
          class="ot-edge-rating__btn ot-edge-rating__btn--primary"
          data-testid="save-edge-rating-btn"
          [disabled]="!canSave()"
          (click)="saveRating()"
        >
          @if (saving()) {
            {{ 'map.rating.savingButton' | otTranslate }}
          } @else {
            {{ 'map.rating.saveButton' | otTranslate }}
          }
        </button>
      </div>
    </ot-dialog>
  `,
  styles: [
    `
      .ot-edge-rating { display: flex; flex-direction: column; gap: 0.875rem; text-align: start; }
      .ot-edge-rating__heading { display: flex; align-items: center; gap: 0.5rem; }
      .ot-edge-rating__swatch { inline-size: 1rem; block-size: 1rem; border-radius: 999px; flex-shrink: 0; }
      .ot-edge-rating__edge-id { margin: 0; font-size: 1rem; font-weight: 600; }
      .ot-edge-rating__stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(11rem, 1fr)); gap: 0.75rem; margin: 0; padding: 0.75rem; border-radius: var(--ot-radius-sm, 0.375rem); background: var(--ot-color-surface-subtle, #f8fafc); border: 1px solid var(--ot-color-border, #cbd5e1); }
      .ot-edge-rating__stat dt { font-size: 0.8125rem; color: var(--ot-color-text-muted, #475569); margin-block-end: 0.25rem; }
      .ot-edge-rating__stat dd { margin: 0; font-size: 0.9375rem; font-weight: 600; }
      .ot-edge-rating__badge { display: inline-block; padding-block: 0.125rem; padding-inline: 0.5rem; border-radius: 999px; color: #fff; font-size: 0.8125rem; }
      .ot-edge-rating__count, .ot-edge-rating__note, .ot-edge-rating__status { margin: 0; font-size: 0.875rem; color: var(--ot-color-text-muted, #475569); }
      .ot-edge-rating__fieldset { margin: 0; padding: 0; border: 0; }
      .ot-edge-rating__legend { font-size: 0.875rem; font-weight: 600; margin-block-end: 0.5rem; }
      .ot-edge-rating__choices { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0.5rem; }
      .ot-edge-rating__choice { display: inline-flex; align-items: center; justify-content: center; gap: 0.375rem; min-block-size: 2.75rem; padding: 0.5rem; border: 2px solid var(--ot-color-border, #cbd5e1); border-radius: var(--ot-radius-sm, 0.375rem); background: var(--ot-color-surface, #fff); color: var(--ot-color-text, #0f172a); font-size: 0.875rem; font-weight: 600; cursor: pointer; }
      .ot-edge-rating__choice--selected { border-color: var(--ot-color-primary, #1b5e20); background: #ecfdf5; }
      .ot-edge-rating__choice-swatch { inline-size: 0.75rem; block-size: 0.75rem; border-radius: 999px; flex-shrink: 0; }
      .ot-edge-rating__alert { padding-block: 0.5rem; padding-inline: 0.75rem; border-radius: var(--ot-radius-sm, 0.375rem); font-size: 0.875rem; }
      .ot-edge-rating__alert--error { background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; }
      .ot-edge-rating__alert--success { background: #ecfdf5; border: 1px solid #a7f3d0; color: #065f46; }
      .ot-edge-rating__actions { display: flex; flex-wrap: wrap; gap: 0.5rem; }
      .ot-edge-rating__btn { min-block-size: 2.75rem; padding-block: 0.5rem; padding-inline: 1rem; border-radius: var(--ot-radius-sm, 0.375rem); border: 1px solid var(--ot-color-border, #cbd5e1); background: var(--ot-color-surface, #fff); color: var(--ot-color-text, #0f172a); font-weight: 600; cursor: pointer; }
      .ot-edge-rating__btn--primary { border-color: var(--ot-color-primary, #1b5e20); background: var(--ot-color-primary, #1b5e20); color: #fff; }
      .ot-edge-rating__btn:disabled { opacity: 0.55; cursor: not-allowed; }
    `,
  ],
})
export class EdgeRatingDialogComponent {
  private readonly api = inject(OnTrackApiClient);
  private readonly apiError = inject(ApiErrorService);
  private readonly i18n = inject(I18nService);
  private readonly destroyRef = inject(DestroyRef);

  readonly open = input<boolean>(false);
  readonly edgeId = input<number | null>(null);
  readonly initialAvgDifficulty = input<number | null>(null);
  readonly initialDisplayLevel = input<DifficultyLevel | null>(null);
  readonly initialReportCount = input<number | null>(null);

  readonly closed = output<void>();
  readonly ratingSaved = output<EdgeRatingSubmittedEvent>();

  readonly difficultyChoices = DIFFICULTY_CHOICES;

  private readonly ratingDataSignal = signal<EdgeRatingResponse | null>(null);
  private readonly selectedDifficultySignal = signal<DifficultyLevel | null>(null);
  private readonly loadingSignal = signal<boolean>(false);
  private readonly savingSignal = signal<boolean>(false);
  private readonly loadErrorSignal = signal<RatingErrorState | null>(null);
  private readonly saveErrorSignal = signal<RatingErrorState | null>(null);
  private readonly saveSuccessSignal = signal<boolean>(false);

  private activeLoadSub: Subscription | null = null;
  private activeSaveSub: Subscription | null = null;

  readonly ratingData = this.ratingDataSignal.asReadonly();
  readonly selectedDifficulty = this.selectedDifficultySignal.asReadonly();
  readonly loading = this.loadingSignal.asReadonly();
  readonly saving = this.savingSignal.asReadonly();
  readonly loadError = this.loadErrorSignal.asReadonly();
  readonly saveError = this.saveErrorSignal.asReadonly();
  readonly saveSuccess = this.saveSuccessSignal.asReadonly();

  readonly effectiveDisplayLevel = computed<DifficultyLevel>(() => {
    const loaded = this.ratingDataSignal();
    if (loaded) {
      return loaded.display_level;
    }
    return this.initialDisplayLevel() ?? 1;
  });

  readonly effectiveAvgDifficulty = computed<number | null>(() => {
    const loaded = this.ratingDataSignal();
    if (loaded) {
      return loaded.avg_difficulty;
    }
    return this.initialAvgDifficulty();
  });

  readonly effectiveReportCount = computed<number>(() => {
    const loaded = this.ratingDataSignal();
    if (loaded) {
      return loaded.report_count;
    }
    return this.initialReportCount() ?? 0;
  });

  readonly ownRatingLevel = computed<DifficultyLevel | null>(
    () => this.ratingDataSignal()?.user_rating ?? null,
  );

  readonly hasSummary = computed<boolean>(
    () => this.ratingDataSignal() !== null || this.initialAvgDifficulty() !== null,
  );

  readonly effectiveColor = computed<string>(() => difficultyColor(this.effectiveDisplayLevel()));

  readonly formattedAvgDifficulty = computed<string>(() => {
    const avg = this.effectiveAvgDifficulty();
    return avg !== null ? avg.toFixed(1) : '—';
  });

  readonly effectiveLevelLabel = computed<string>(() => {
    // Depend on active language signal so label updates live on he <-> en switch.
    this.i18n.language();
    return this.i18n.translate(difficultyLevelToI18nKey(this.effectiveDisplayLevel()));
  });

  readonly canSave = computed<boolean>(
    () =>
      this.open() &&
      this.edgeId() !== null &&
      this.selectedDifficultySignal() !== null &&
      !this.loadingSignal() &&
      !this.savingSignal(),
  );

  constructor() {
    registerMapI18nScope(this.i18n);

    effect(() => {
      const isOpen = this.open();
      const targetEdgeId = this.edgeId();

      this.cancelSubscriptions();
      this.saveErrorSignal.set(null);
      this.saveSuccessSignal.set(false);
      this.loadErrorSignal.set(null);

      if (!isOpen || targetEdgeId === null) {
        this.loadingSignal.set(false);
        this.savingSignal.set(false);
        this.ratingDataSignal.set(null);
        this.selectedDifficultySignal.set(null);
        return;
      }

      this.ratingDataSignal.set(null);
      this.selectedDifficultySignal.set(null);
      this.loadingSignal.set(true);

      this.activeLoadSub = this.api.getEdgeRating(targetEdgeId).subscribe({
        next: (response) => {
          this.ratingDataSignal.set(response);
          this.selectedDifficultySignal.set(response.user_rating ?? null);
          this.loadingSignal.set(false);
        },
        error: (error: unknown) => {
          const normalized = this.apiError.getNormalizedError(error);
          this.loadErrorSignal.set({
            i18nKey: this.i18n.hasKey(normalized.i18nKey)
              ? normalized.i18nKey
              : FALLBACK_ERROR_I18N_KEY,
            retryAfterSeconds: normalized.retryAfterSeconds,
          });
          this.loadingSignal.set(false);
        },
      });
    });

    this.destroyRef.onDestroy(() => {
      this.cancelSubscriptions();
    });
  }

  selectDifficulty(level: DifficultyLevel): void {
    this.selectedDifficultySignal.set(level);
    this.saveErrorSignal.set(null);
    this.saveSuccessSignal.set(false);
  }

  saveRating(): void {
    const id = this.edgeId();
    const difficulty = this.selectedDifficultySignal();
    if (id === null || difficulty === null || this.savingSignal()) {
      return;
    }

    this.activeSaveSub?.unsubscribe();
    this.savingSignal.set(true);
    this.saveErrorSignal.set(null);
    this.saveSuccessSignal.set(false);

    this.activeSaveSub = this.api.putEdgeRating(id, { difficulty }).subscribe({
      next: (response) => {
        this.ratingDataSignal.set(response);
        this.selectedDifficultySignal.set(response.user_rating ?? difficulty);
        this.savingSignal.set(false);
        this.saveSuccessSignal.set(true);
        this.ratingSaved.emit({ edgeId: id, difficulty, response });
      },
      error: (error: unknown) => {
        // AC-76: failed save retains prior ratingDataSignal state unchanged.
        const normalized = this.apiError.getNormalizedError(error);
        this.saveErrorSignal.set({
          i18nKey: this.i18n.hasKey(normalized.i18nKey)
            ? normalized.i18nKey
            : FALLBACK_ERROR_I18N_KEY,
          retryAfterSeconds: normalized.retryAfterSeconds,
        });
        this.savingSignal.set(false);
      },
    });
  }

  handleClose(): void {
    this.cancelSubscriptions();
    this.closed.emit();
  }

  colorForLevel(level: DifficultyLevel): string {
    return difficultyColor(level);
  }

  difficultyLevelKey(level: DifficultyLevel): string {
    return difficultyLevelToI18nKey(level);
  }

  private cancelSubscriptions(): void {
    this.activeLoadSub?.unsubscribe();
    this.activeLoadSub = null;
    this.activeSaveSub?.unsubscribe();
    this.activeSaveSub = null;
  }
}
