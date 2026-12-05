import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  inject,
  signal,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { finalize } from 'rxjs';
import {
  OnTrackApiClient,
  type BatchImportSource,
  type BatchImportStatus,
  type BatchImportStatusResponse,
} from '../../api-client';
import {
  ApiErrorService,
  I18nService,
  OtDirDirective,
  OtTranslatePipe,
  type NormalizedApiError,
  type TranslationParams,
} from '../../core';
import { registerAdminI18nScope, resolveAdminErrorKey } from './admin-i18n';

@Component({
  selector: 'ot-admin-imports-page',
  standalone: true,
  imports: [OtDirDirective, OtTranslatePipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <section class="ot-admin-imports" otDir data-testid="admin-imports-page">
      <header class="ot-admin-imports__header">
        <h2 class="ot-admin-imports__title">{{ 'admin.imports.title' | otTranslate }}</h2>
        <p class="ot-admin-imports__desc">{{ 'admin.imports.description' | otTranslate }}</p>
      </header>

      <div class="ot-admin-imports__grid">
        <article class="ot-card ot-import-card">
          <h3 class="ot-import-card__title">{{ 'admin.imports.cards.cloudTitle' | otTranslate }}</h3>
          <p class="ot-import-card__desc">{{ 'admin.imports.cards.cloudDescription' | otTranslate }}</p>
          <button
            type="button"
            class="ot-btn ot-btn-primary"
            [disabled]="submittingSource() !== null"
            data-testid="import-cloud-btn"
            (click)="triggerImport('cloud')"
          >
            @if (submittingSource() === 'cloud') {
              {{ 'admin.imports.actions.starting' | otTranslate }}
            } @else {
              {{ 'admin.imports.actions.cloud' | otTranslate }}
            }
          </button>
        </article>

        <article class="ot-card ot-import-card">
          <h3 class="ot-import-card__title">{{ 'admin.imports.cards.serverTitle' | otTranslate }}</h3>
          <p class="ot-import-card__desc">{{ 'admin.imports.cards.serverDescription' | otTranslate }}</p>
          <button
            type="button"
            class="ot-btn ot-btn-primary"
            [disabled]="submittingSource() !== null"
            data-testid="import-server-btn"
            (click)="triggerImport('server')"
          >
            @if (submittingSource() === 'server') {
              {{ 'admin.imports.actions.starting' | otTranslate }}
            } @else {
              {{ 'admin.imports.actions.server' | otTranslate }}
            }
          </button>
        </article>
      </div>

      @if (error(); as err) {
        <div class="ot-alert ot-alert--error" role="alert" data-testid="batch-import-error">
          {{ errorKey(err) | otTranslate: errorParams(err) }}
        </div>
      }

      @if (acknowledgement(); as ack) {
        <section class="ot-card ot-import-ack" role="status" data-testid="batch-import-ack">
          <h3 class="ot-import-ack__title">{{ 'admin.imports.ack.title' | otTranslate }}</h3>
          <dl class="ot-import-ack__list">
            <div class="ot-import-ack__row">
              <dt>{{ 'admin.imports.ack.batchId' | otTranslate }}</dt>
              <dd data-testid="ack-batch-id"><bdi>{{ ack.batch_id }}</bdi></dd>
            </div>
            <div class="ot-import-ack__row">
              <dt>{{ 'admin.imports.ack.status' | otTranslate }}</dt>
              <dd data-testid="ack-status">{{ statusKey(ack.status) | otTranslate }}</dd>
            </div>
            <div class="ot-import-ack__row">
              <dt>{{ 'admin.imports.ack.source' | otTranslate }}</dt>
              <dd data-testid="ack-source">{{ sourceKey(ack.source) | otTranslate }}</dd>
            </div>
            <div class="ot-import-ack__row">
              <dt>{{ 'admin.imports.ack.totalFiles' | otTranslate }}</dt>
              <dd data-testid="ack-total-files"><bdi>{{ ack.total_files }}</bdi></dd>
            </div>
            <div class="ot-import-ack__row">
              <dt>{{ 'admin.imports.ack.startedAt' | otTranslate }}</dt>
              <dd data-testid="ack-started-at"><bdi>{{ ack.started_at }}</bdi></dd>
            </div>
          </dl>
        </section>
      }
    </section>
  `,
  styles: [
    `
      .ot-admin-imports {
        display: flex;
        flex-direction: column;
        gap: var(--ot-space-4, 1rem);
        text-align: start;
      }

      .ot-admin-imports__title {
        margin: 0;
        font-size: 1.25rem;
        font-weight: 700;
        color: var(--ot-color-text, #0f172a);
      }

      .ot-admin-imports__desc {
        margin-block-start: var(--ot-space-1, 0.25rem);
        margin-block-end: 0;
        font-size: 0.9375rem;
        color: var(--ot-color-text-muted, #475569);
      }

      .ot-admin-imports__grid {
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(17rem, 1fr));
        gap: var(--ot-space-4, 1rem);
      }

      .ot-import-card {
        display: flex;
        flex-direction: column;
        align-items: flex-start;
        justify-content: space-between;
        gap: var(--ot-space-3, 0.75rem);
      }

      .ot-import-card__title {
        margin: 0;
        font-size: 1.0625rem;
        font-weight: 600;
        color: var(--ot-color-text, #0f172a);
      }

      .ot-import-card__desc {
        margin: 0;
        font-size: 0.9375rem;
        color: var(--ot-color-text-muted, #475569);
      }

      .ot-import-ack {
        border-color: #86efac;
        background-color: #f0fdf4;
      }

      .ot-import-ack__title {
        margin-block-start: 0;
        margin-block-end: var(--ot-space-3, 0.75rem);
        font-size: 1rem;
        font-weight: 700;
        color: #166534;
      }

      .ot-import-ack__list {
        margin: 0;
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(12rem, 1fr));
        gap: var(--ot-space-3, 0.75rem);
      }

      .ot-import-ack__row dt {
        font-size: 0.8125rem;
        color: var(--ot-color-text-muted, #475569);
      }

      .ot-import-ack__row dd {
        margin: 0;
        margin-block-start: 0.125rem;
        font-size: 0.9375rem;
        font-weight: 600;
        color: var(--ot-color-text, #0f172a);
        word-break: break-word;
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
export class AdminImportsPageComponent {
  private readonly api = inject(OnTrackApiClient);
  private readonly apiError = inject(ApiErrorService);
  private readonly i18n = inject(I18nService);
  private readonly destroyRef = inject(DestroyRef);

  readonly submittingSource = signal<BatchImportSource | null>(null);
  readonly acknowledgement = signal<BatchImportStatusResponse | null>(null);
  readonly error = signal<NormalizedApiError | null>(null);

  constructor() {
    registerAdminI18nScope(this.i18n);
  }

  triggerImport(source: BatchImportSource): void {
    if (this.submittingSource() !== null) {
      return;
    }
    this.error.set(null);
    this.submittingSource.set(source);

    // AC-43 & AC-49: Batch import trigger MUST NOT show the global loading overlay.
    this.api
      .startAdminBatchImport({ source })
      .pipe(
        takeUntilDestroyed(this.destroyRef),
        finalize(() => this.submittingSource.set(null)),
      )
      .subscribe({
        next: (response) => {
          this.acknowledgement.set(response);
        },
        error: (err: unknown) => {
          this.error.set(this.apiError.getNormalizedError(err));
        },
      });
  }

  sourceKey(source: BatchImportSource): string {
    return source === 'cloud' ? 'admin.imports.sources.cloud' : 'admin.imports.sources.server';
  }

  statusKey(status: BatchImportStatus): string {
    switch (status) {
      case 'QUEUED':
        return 'admin.imports.statuses.QUEUED';
      case 'RUNNING':
        return 'admin.imports.statuses.RUNNING';
      case 'COMPLETED':
        return 'admin.imports.statuses.COMPLETED';
      case 'COMPLETED_WITH_ERRORS':
        return 'admin.imports.statuses.COMPLETED_WITH_ERRORS';
      case 'FAILED':
        return 'admin.imports.statuses.FAILED';
    }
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
