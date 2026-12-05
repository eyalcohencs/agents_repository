import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  ElementRef,
  computed,
  effect,
  inject,
  input,
  output,
  signal,
  viewChild,
} from '@angular/core';
import { type Subscription, catchError, of } from 'rxjs';
import {
  OnTrackApiClient,
  type CoordinateSchema,
  type DifficultyLevel,
  type UploadConfirmResponse,
  type UploadValidateResponse,
} from '../../api-client';
import { ApiErrorService, I18nService, OtTranslatePipe } from '../../core';
import {
  ISRAEL_DEFAULT_CENTER,
  difficultyColor,
  difficultyLevelToI18nKey,
} from '../../shared/contracts';
import {
  OtMapComponent,
  type OtMapBounds,
  type OtMapPolyline,
} from '../../shared/map';
import { OtDialogComponent, OtDifficultyLegendComponent } from '../../shared/ui';
import { registerUploadI18nScope } from './upload-i18n';
import {
  buildPreviewPolylines,
  computeSegmentsBounds,
  computeSegmentsCenter,
  createIdempotencyKey,
} from './upload-preview.util';

interface LocalizedErrorState {
  readonly code: string;
  readonly i18nKey: string;
  readonly retryAfterSeconds: number | null;
}

interface PendingIdempotencyState {
  readonly uploadId: string;
  readonly difficulty: DifficultyLevel;
  readonly key: string;
}

const DIFFICULTY_CHOICES: readonly DifficultyLevel[] = [1, 2, 3];

@Component({
  selector: 'ot-upload-modal',
  standalone: true,
  imports: [OtDialogComponent, OtMapComponent, OtDifficultyLegendComponent, OtTranslatePipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <ot-dialog
      [open]="open()"
      titleKey="upload.modal.title"
      descriptionKey="upload.modal.description"
      [mobileFullScreen]="true"
      [closeOnBackdrop]="!confirming()"
      [closeOnEscape]="!confirming()"
      [showCloseButton]="!confirming()"
      (closed)="handleCloseRequest()"
    >
      <div class="ot-upload-modal" data-testid="upload-modal-body">
        @if (!draft()) {
          <section class="ot-upload-step" data-testid="upload-step-select">
            <h3 class="ot-upload-step__title">
              {{ 'upload.modal.step1Title' | otTranslate }}
            </h3>

            <div class="ot-upload-dropzone">
              <label class="ot-upload-file-label" for="ot-upload-track-file-input">
                {{ 'upload.modal.fileInputLabel' | otTranslate }}
              </label>

              <input
                #fileInput
                id="ot-upload-track-file-input"
                type="file"
                class="ot-upload-file-input"
                accept=".gpx,.kml,.twl,application/gpx+xml,application/xml,text/xml"
                [disabled]="validating()"
                (change)="onFileInputChange($event)"
                data-testid="upload-file-input"
              />

              <button
                type="button"
                class="ot-btn ot-btn-primary ot-upload-pick-btn"
                [disabled]="validating()"
                (click)="triggerFilePicker()"
                data-testid="upload-choose-file-btn"
              >
                {{ 'upload.modal.chooseFile' | otTranslate }}
              </button>

              <p class="ot-upload-hint">{{ 'upload.modal.supportedFormats' | otTranslate }}</p>
              @if (maxUploadMb(); as maxMb) {
                <p class="ot-upload-hint">
                  {{ 'upload.modal.maxFileSizeHint' | otTranslate: { maxMb } }}
                </p>
              }
            </div>

            @if (validating()) {
              <p
                class="ot-upload-status"
                role="status"
                aria-live="polite"
                data-testid="upload-validating-status"
              >
                {{ 'upload.modal.validating' | otTranslate }}
              </p>
            }

            @if (validationError(); as err) {
              <div
                class="ot-upload-alert ot-upload-alert--error"
                role="alert"
                data-testid="upload-validation-error"
                [attr.data-error-code]="err.code"
              >
                {{
                  err.i18nKey
                    | otTranslate
                      : (err.retryAfterSeconds ? { seconds: err.retryAfterSeconds } : undefined)
                }}
              </div>
            }
          </section>
        } @else {
          @if (draft(); as activeDraft) {
            <section class="ot-upload-step" data-testid="upload-step-preview">
              <div class="ot-upload-step__header">
                <h3 class="ot-upload-step__title">
                  {{ 'upload.modal.step2Title' | otTranslate }}
                </h3>
                <button
                  type="button"
                  class="ot-btn ot-upload-replace-btn"
                  [disabled]="confirming()"
                  (click)="replaceDraftFile()"
                  data-testid="upload-replace-file-btn"
                >
                  {{ 'upload.modal.replaceFile' | otTranslate }}
                </button>
              </div>

              <div class="ot-upload-file-meta" data-testid="upload-draft-meta">
                <span class="ot-upload-file-meta__label">
                  {{ 'upload.modal.selectedFileLabel' | otTranslate }}
                </span>
                <bdi dir="ltr" class="ot-upload-file-meta__name" data-testid="upload-draft-filename">
                  {{ activeDraft.filename }}
                </bdi>
                <div class="ot-upload-file-meta__chips">
                  <span class="ot-upload-chip">
                    {{ 'upload.modal.pointCount' | otTranslate: { count: activeDraft.point_count } }}
                  </span>
                  <span class="ot-upload-chip" data-testid="upload-segment-count">
                    {{
                      'upload.modal.segmentCount'
                        | otTranslate: { count: activeDraft.segments.length }
                    }}
                  </span>
                </div>
              </div>

              @if (activeDraft.segments.length > 1) {
                <p class="ot-upload-info" data-testid="upload-multi-segment-notice">
                  {{
                    'upload.modal.multiSegmentNotice'
                      | otTranslate: { count: activeDraft.segments.length }
                  }}
                </p>
              }

              <div class="ot-upload-preview">
                <p class="ot-upload-preview__heading">
                  {{ 'upload.modal.previewHeading' | otTranslate }}
                </p>
                <div class="ot-upload-preview__map">
                  <ot-map
                    #previewMap
                    [center]="previewCenter()"
                    [polylines]="previewPolylines()"
                    [showModeToggle]="false"
                    [preferCanvas]="true"
                    data-testid="upload-preview-map"
                  />
                </div>
                <ot-difficulty-legend [showExternalConnectorNote]="false" [compact]="true" />
                @if (selectedDifficulty() === null) {
                  <p class="ot-upload-hint" data-testid="upload-unrated-hint">
                    {{ 'upload.modal.previewUnratedHint' | otTranslate }}
                  </p>
                }
              </div>

              <fieldset class="ot-upload-difficulty" [disabled]="confirming()">
                <legend class="ot-upload-difficulty__legend">
                  {{ 'upload.modal.difficultyHeading' | otTranslate }}
                </legend>
                <p class="ot-upload-hint">{{ 'upload.modal.difficultyHint' | otTranslate }}</p>

                <div
                  class="ot-upload-difficulty__choices"
                  role="radiogroup"
                  [attr.aria-label]="'upload.modal.difficultyGroupLabel' | otTranslate"
                >
                  @for (level of difficultyChoices; track level) {
                    <button
                      type="button"
                      role="radio"
                      class="ot-upload-difficulty__choice"
                      [class.ot-upload-difficulty__choice--selected]="
                        selectedDifficulty() === level
                      "
                      [attr.aria-checked]="selectedDifficulty() === level"
                      [attr.data-difficulty]="level"
                      (click)="selectDifficulty(level)"
                    >
                      <span
                        class="ot-upload-difficulty__swatch"
                        [style.background-color]="colorForLevel(level)"
                        aria-hidden="true"
                      ></span>
                      <span>{{ difficultyLevelKey(level) | otTranslate }}</span>
                    </button>
                  }
                </div>
              </fieldset>

              @if (confirming()) {
                <p
                  class="ot-upload-status"
                  role="status"
                  aria-live="polite"
                  data-testid="upload-confirming-status"
                >
                  {{ 'upload.modal.confirming' | otTranslate }}
                </p>
              }

              @if (confirmError(); as err) {
                <div
                  class="ot-upload-alert ot-upload-alert--error"
                  role="alert"
                  data-testid="upload-confirm-error"
                  [attr.data-error-code]="err.code"
                >
                  {{
                    err.i18nKey
                      | otTranslate
                        : (err.retryAfterSeconds ? { seconds: err.retryAfterSeconds } : undefined)
                  }}
                </div>
              }
            </section>
          }
        }
      </div>

      <ng-container otDialogActions>
        <button
          type="button"
          class="ot-btn"
          [disabled]="confirming()"
          (click)="handleCloseRequest()"
          data-testid="upload-cancel-btn"
        >
          {{ 'upload.modal.cancelButton' | otTranslate }}
        </button>

        @if (draft()) {
          <button
            type="button"
            class="ot-btn ot-btn-primary"
            [disabled]="!canConfirm()"
            (click)="confirmActiveDraft()"
            data-testid="upload-confirm-btn"
          >
            {{ 'upload.modal.confirmButton' | otTranslate }}
          </button>
        }
      </ng-container>
    </ot-dialog>
  `,
  styles: [
    `
      .ot-upload-modal, .ot-upload-step { display: flex; flex-direction: column; gap: 0.875rem; text-align: start; }
      .ot-upload-step__header { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 0.5rem; }
      .ot-upload-step__title { margin: 0; font-size: 1rem; font-weight: 600; color: var(--ot-color-text); }
      .ot-upload-dropzone, .ot-upload-file-meta { display: flex; flex-direction: column; background: var(--ot-color-surface-subtle); }
      .ot-upload-dropzone { align-items: flex-start; gap: 0.625rem; padding-block: 1.25rem; padding-inline: 1rem; border: 2px dashed var(--ot-color-border); border-radius: var(--ot-radius-md); }
      .ot-upload-file-label, .ot-upload-difficulty__legend { padding: 0; font-size: 0.9375rem; font-weight: 600; }
      .ot-upload-file-input { position: absolute; inline-size: 1px; block-size: 1px; overflow: hidden; clip-path: inset(50%); }
      .ot-upload-hint, .ot-upload-file-meta__label, .ot-upload-status { margin: 0; font-size: 0.8125rem; color: var(--ot-color-text-muted); }
      .ot-upload-status { font-size: 0.875rem; }
      .ot-upload-file-meta { gap: 0.375rem; padding-block: 0.75rem; padding-inline: 0.875rem; border: 1px solid var(--ot-color-border); border-radius: var(--ot-radius-sm); }
      .ot-upload-file-meta__name { font-weight: 600; overflow-wrap: anywhere; }
      .ot-upload-file-meta__chips { display: flex; flex-wrap: wrap; gap: 0.375rem; }
      .ot-upload-chip { padding-block: 0.125rem; padding-inline: 0.5rem; border-radius: 999px; background: var(--ot-color-surface); border: 1px solid var(--ot-color-border); font-size: 0.75rem; }
      .ot-upload-info, .ot-upload-alert { margin: 0; padding-block: 0.5rem; padding-inline: 0.75rem; border-radius: var(--ot-radius-sm); font-size: 0.875rem; }
      .ot-upload-info { background: #eff6ff; color: #1e40af; font-size: 0.8125rem; }
      .ot-upload-alert--error { background: #fef2f2; border: 1px solid #fecaca; color: var(--ot-color-danger); }
      .ot-upload-preview, .ot-upload-difficulty { margin: 0; padding: 0; border: 0; display: flex; flex-direction: column; gap: 0.5rem; }
      .ot-upload-preview__heading { margin: 0; font-size: 0.875rem; font-weight: 600; }
      .ot-upload-preview__map { inline-size: 100%; min-block-size: 18rem; block-size: 18rem; }
      .ot-upload-difficulty__choices { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0.5rem; }
      .ot-upload-difficulty__choice { display: inline-flex; align-items: center; justify-content: center; gap: 0.375rem; min-block-size: var(--ot-touch-target-min); padding: 0.5rem; border-radius: var(--ot-radius-sm); border: 2px solid var(--ot-color-border); background: var(--ot-color-surface); color: var(--ot-color-text); font-size: 0.875rem; font-weight: 500; cursor: pointer; }
      .ot-upload-difficulty__choice--selected { border-color: var(--ot-color-primary); background: #ecfdf5; font-weight: 600; }
      .ot-upload-difficulty__swatch { inline-size: 0.75rem; block-size: 0.75rem; border-radius: 999px; flex-shrink: 0; }
      @media (max-width: 640px) { .ot-upload-difficulty__choices { grid-template-columns: 1fr; } }
    `,
  ],
})
export class UploadModalComponent {
  private readonly api = inject(OnTrackApiClient);
  private readonly apiError = inject(ApiErrorService);
  private readonly i18n = inject(I18nService);
  private readonly destroyRef = inject(DestroyRef);

  private readonly fileInputRef = viewChild<ElementRef<HTMLInputElement>>('fileInput');
  private readonly previewMapRef = viewChild<OtMapComponent>('previewMap');

  readonly open = input<boolean>(false);
  readonly maxUploadMb = input<number | null>(null);

  readonly closed = output<void>();
  readonly confirmed = output<UploadConfirmResponse>();

  readonly difficultyChoices = DIFFICULTY_CHOICES;

  private readonly draftSignal = signal<UploadValidateResponse | null>(null);
  private readonly validatingSignal = signal<boolean>(false);
  private readonly validationErrorSignal = signal<LocalizedErrorState | null>(null);
  private readonly selectedDifficultySignal = signal<DifficultyLevel | null>(null);
  private readonly confirmingSignal = signal<boolean>(false);
  private readonly confirmErrorSignal = signal<LocalizedErrorState | null>(null);

  private pendingIdempotency: PendingIdempotencyState | null = null;
  private activeValidateSub: Subscription | null = null;
  private activeConfirmSub: Subscription | null = null;
  private lastFittedDraftId: string | null = null;
  private destroyed = false;

  readonly draft = this.draftSignal.asReadonly();
  readonly validating = this.validatingSignal.asReadonly();
  readonly validationError = this.validationErrorSignal.asReadonly();
  readonly selectedDifficulty = this.selectedDifficultySignal.asReadonly();
  readonly confirming = this.confirmingSignal.asReadonly();
  readonly confirmError = this.confirmErrorSignal.asReadonly();

  readonly previewPolylines = computed<readonly OtMapPolyline[]>(() => {
    const activeDraft = this.draftSignal();
    if (!activeDraft) {
      return [];
    }
    return buildPreviewPolylines(
      activeDraft.upload_id,
      activeDraft.segments,
      this.selectedDifficultySignal(),
    );
  });

  readonly previewBounds = computed<OtMapBounds | null>(() => {
    const activeDraft = this.draftSignal();
    if (!activeDraft) {
      return null;
    }
    return computeSegmentsBounds(activeDraft.segments);
  });

  readonly previewCenter = computed<CoordinateSchema>(() => {
    const activeDraft = this.draftSignal();
    if (!activeDraft) {
      return ISRAEL_DEFAULT_CENTER;
    }
    return computeSegmentsCenter(activeDraft.segments);
  });

  readonly canConfirm = computed<boolean>(
    () =>
      this.draftSignal() !== null &&
      this.selectedDifficultySignal() !== null &&
      !this.confirmingSignal() &&
      !this.validatingSignal(),
  );

  constructor() {
    registerUploadI18nScope(this.i18n);

    effect(() => {
      const map = this.previewMapRef();
      const bounds = this.previewBounds();
      const draftId = this.draftSignal()?.upload_id ?? null;

      if (!map || !bounds || !draftId || draftId === this.lastFittedDraftId) {
        return;
      }

      if (map.getViewport() !== null) {
        this.lastFittedDraftId = draftId;
        map.fitBounds(bounds);
      } else {
        queueMicrotask(() => {
          if (this.destroyed || this.draftSignal()?.upload_id !== draftId) {
            return;
          }
          const latestMap = this.previewMapRef();
          if (latestMap) {
            this.lastFittedDraftId = draftId;
            latestMap.fitBounds(bounds);
          }
        });
      }
    });

    this.destroyRef.onDestroy(() => {
      this.destroyed = true;
      this.activeValidateSub?.unsubscribe();
      this.activeConfirmSub?.unsubscribe();
    });
  }

  triggerFilePicker(): void {
    this.fileInputRef()?.nativeElement.click();
  }

  onFileInputChange(event: Event): void {
    const inputEl = event.target as HTMLInputElement | null;
    const file = inputEl?.files?.item(0) ?? null;
    if (inputEl) {
      inputEl.value = '';
    }
    if (!file) {
      return;
    }
    this.selectFile(file);
  }

  selectFile(file: File): void {
    if (this.validatingSignal() || this.confirmingSignal()) {
      return;
    }

    const previousDraft = this.draftSignal();
    if (previousDraft) {
      this.deleteDraftBestEffort(previousDraft.upload_id);
      this.draftSignal.set(null);
      this.lastFittedDraftId = null;
    }

    this.selectedDifficultySignal.set(null);
    this.pendingIdempotency = null;
    this.confirmErrorSignal.set(null);
    this.validationErrorSignal.set(null);
    this.validatingSignal.set(true);

    this.activeValidateSub?.unsubscribe();
    this.activeValidateSub = this.api.validateUpload(file, file.name).subscribe({
      next: (response) => {
        this.validatingSignal.set(false);
        this.draftSignal.set(response);
        this.selectedDifficultySignal.set(null);
        this.pendingIdempotency = null;
        this.lastFittedDraftId = null;
      },
      error: (err: unknown) => {
        this.validatingSignal.set(false);
        this.validationErrorSignal.set(this.normalizeError(err));
      },
    });
  }

  replaceDraftFile(): void {
    if (this.confirmingSignal()) {
      return;
    }

    const activeDraft = this.draftSignal();
    if (activeDraft) {
      this.deleteDraftBestEffort(activeDraft.upload_id);
    }

    this.draftSignal.set(null);
    this.selectedDifficultySignal.set(null);
    this.pendingIdempotency = null;
    this.confirmErrorSignal.set(null);
    this.validationErrorSignal.set(null);
    this.lastFittedDraftId = null;
  }

  selectDifficulty(level: DifficultyLevel): void {
    if (this.confirmingSignal()) {
      return;
    }
    if (this.selectedDifficultySignal() !== level) {
      this.selectedDifficultySignal.set(level);
      this.confirmErrorSignal.set(null);
      if (this.pendingIdempotency && this.pendingIdempotency.difficulty !== level) {
        this.pendingIdempotency = null;
      }
    }
  }

  confirmActiveDraft(): void {
    const activeDraft = this.draftSignal();
    const difficulty = this.selectedDifficultySignal();
    if (!activeDraft || difficulty === null || this.confirmingSignal() || this.validatingSignal()) {
      return;
    }

    const idempotencyKey = this.getOrCreateIdempotencyKey(activeDraft.upload_id, difficulty);
    this.confirmErrorSignal.set(null);
    this.confirmingSignal.set(true);

    this.activeConfirmSub?.unsubscribe();
    this.activeConfirmSub = this.api
      .confirmUpload(activeDraft.upload_id, { overall_difficulty: difficulty }, idempotencyKey)
      .subscribe({
        next: (response) => {
          this.resetState();
          this.confirmed.emit(response);
          this.closed.emit();
        },
        error: (err: unknown) => {
          this.confirmingSignal.set(false);
          const normalized = this.normalizeError(err);
          if (normalized.code === 'IDEMPOTENCY_KEY_MISMATCH') {
            this.pendingIdempotency = null;
          }
          this.confirmErrorSignal.set(normalized);
        },
      });
  }

  handleCloseRequest(): void {
    if (this.confirmingSignal()) {
      return;
    }

    const activeDraft = this.draftSignal();
    if (activeDraft) {
      this.deleteDraftBestEffort(activeDraft.upload_id);
    }

    this.resetState();
    this.closed.emit();
  }

  colorForLevel(level: DifficultyLevel): string {
    return difficultyColor(level);
  }

  difficultyLevelKey(level: DifficultyLevel): string {
    return difficultyLevelToI18nKey(level);
  }

  private getOrCreateIdempotencyKey(uploadId: string, difficulty: DifficultyLevel): string {
    if (
      this.pendingIdempotency &&
      this.pendingIdempotency.uploadId === uploadId &&
      this.pendingIdempotency.difficulty === difficulty
    ) {
      return this.pendingIdempotency.key;
    }

    const key = createIdempotencyKey();
    this.pendingIdempotency = { uploadId, difficulty, key };
    return key;
  }

  private deleteDraftBestEffort(uploadId: string): void {
    this.api
      .deleteUploadDraft(uploadId)
      .pipe(catchError(() => of(null)))
      .subscribe();
  }

  private resetState(): void {
    this.activeValidateSub?.unsubscribe();
    this.activeValidateSub = null;
    this.activeConfirmSub?.unsubscribe();
    this.activeConfirmSub = null;
    this.draftSignal.set(null);
    this.validatingSignal.set(false);
    this.validationErrorSignal.set(null);
    this.selectedDifficultySignal.set(null);
    this.confirmingSignal.set(false);
    this.confirmErrorSignal.set(null);
    this.pendingIdempotency = null;
    this.lastFittedDraftId = null;
  }

  private normalizeError(err: unknown): LocalizedErrorState {
    const normalized = this.apiError.getNormalizedError(err);
    const key = this.i18n.hasKey(normalized.i18nKey)
      ? normalized.i18nKey
      : 'shared.errors.INTERNAL_ERROR';
    return {
      code: normalized.code,
      i18nKey: key,
      retryAfterSeconds: normalized.retryAfterSeconds,
    };
  }
}
