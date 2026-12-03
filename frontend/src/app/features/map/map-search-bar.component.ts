import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  computed,
  inject,
  output,
  signal,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import {
  EMPTY,
  Subject,
  catchError,
  debounce,
  filter,
  finalize,
  map,
  of,
  switchMap,
  tap,
  timer,
} from 'rxjs';
import {
  OnTrackApiClient,
  type LocationSearchResultSchema,
} from '../../api-client';
import { ApiErrorService, I18nService, OtTranslatePipe } from '../../core';
import type { MapSearchSelectionEvent } from '../../shared/contracts';
import { registerMapI18nScope } from './map-i18n';

export const MAP_SEARCH_DEBOUNCE_MS = 300;

interface SearchTriggerEvent {
  readonly term: string;
  readonly immediate: boolean;
}

const FALLBACK_ERROR_I18N_KEY = 'shared.errors.INTERNAL_ERROR';

interface SearchErrorState {
  readonly status: number;
  readonly code: string;
  readonly i18nKey: string;
  readonly retryAfterSeconds: number | null;
}

@Component({
  selector: 'ot-map-search-bar',
  standalone: true,
  imports: [OtTranslatePipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <div class="ot-map-search" data-testid="map-search-bar">
      <label class="ot-map-search__label" for="ot-map-search-input">
        {{ 'map.search.label' | otTranslate }}
      </label>

      <div class="ot-map-search__input-row">
        <input
          id="ot-map-search-input"
          type="search"
          class="ot-map-search__input"
          autocomplete="off"
          [value]="query()"
          [placeholder]="'map.search.placeholder' | otTranslate"
          [attr.aria-label]="'map.search.label' | otTranslate"
          (input)="onQueryInput($event)"
          (keydown.enter)="onEnterSubmit($event)"
        />
        @if (query().length > 0 || selectedResult() !== null) {
          <button
            type="button"
            class="ot-map-search__clear-btn"
            data-testid="map-search-clear"
            [attr.aria-label]="'map.search.clearLabel' | otTranslate"
            (click)="clear()"
          >
            <span aria-hidden="true">&times;</span>
          </button>
        }
      </div>

      @if (searching()) {
        <p
          class="ot-map-search__status"
          role="status"
          aria-live="polite"
          data-testid="map-search-loading"
        >
          {{ 'map.search.searching' | otTranslate }}
        </p>
      }

      @if (error(); as err) {
        <div
          class="ot-map-search__feedback ot-map-search__feedback--error"
          role="alert"
          data-testid="map-search-error"
        >
          <span>
            {{
              err.i18nKey
                | otTranslate: (err.retryAfterSeconds ? { seconds: err.retryAfterSeconds } : undefined)
            }}
          </span>
          <button
            type="button"
            class="ot-map-search__retry-btn"
            data-testid="map-search-retry"
            (click)="retrySearch()"
          >
            {{ 'map.search.retry' | otTranslate }}
          </button>
        </div>
      }

      @if (showEmptyState()) {
        <p
          class="ot-map-search__feedback ot-map-search__feedback--empty"
          role="status"
          aria-live="polite"
          data-testid="map-search-empty"
        >
          {{ 'map.search.emptyResults' | otTranslate: { query: lastQuery() } }}
        </p>
      }

      @if (results().length > 0) {
        <div class="ot-map-search__results-wrap">
          @if (results().length > 1) {
            <p class="ot-map-search__ambiguous" data-testid="map-search-ambiguous">
              {{ 'map.search.ambiguousHint' | otTranslate: { count: results().length } }}
            </p>
          }

          <ul
            class="ot-map-search__results"
            role="listbox"
            [attr.aria-label]="'map.search.resultsLabel' | otTranslate"
            data-testid="map-search-results"
          >
            @for (item of results(); track item.place_id) {
              <li class="ot-map-search__result-item" role="option" [attr.aria-selected]="isSelected(item)">
                <button
                  type="button"
                  class="ot-map-search__result-btn"
                  [class.ot-map-search__result-btn--active]="isSelected(item)"
                  [attr.data-place-id]="item.place_id"
                  (click)="selectResult(item)"
                >
                  <span class="ot-map-search__result-name">{{ item.display_name }}</span>
                  @if (item.address) {
                    <span class="ot-map-search__result-addr">{{ item.address }}</span>
                  }
                </button>
              </li>
            }
          </ul>
        </div>
      }

      @if (selectedResult(); as selected) {
        <div class="ot-map-search__selected" data-testid="map-search-selected">
          <div class="ot-map-search__selected-header">
            <span class="ot-map-search__selected-tag">
              {{ 'map.search.selectedLocation' | otTranslate }}
            </span>
            <strong class="ot-map-search__selected-name">{{ selected.display_name }}</strong>
          </div>
          <div class="ot-map-search__selected-actions">
            <button
              type="button"
              class="ot-map-search__action-btn"
              data-testid="search-set-start"
              (click)="emitEndpointAction('set_start')"
            >
              {{ 'map.search.setAsStart' | otTranslate }}
            </button>
            <button
              type="button"
              class="ot-map-search__action-btn"
              data-testid="search-set-finish"
              (click)="emitEndpointAction('set_finish')"
            >
              {{ 'map.search.setAsFinish' | otTranslate }}
            </button>
          </div>
        </div>
      }
    </div>
  `,
  styles: [
    `
      .ot-map-search { display: flex; flex-direction: column; gap: 0.5rem; inline-size: 100%; min-inline-size: 0; text-align: start; }
      .ot-map-search__label { font-size: 0.875rem; font-weight: 600; color: var(--ot-color-text, #0f172a); }
      .ot-map-search__input-row { display: flex; align-items: stretch; gap: 0.375rem; inline-size: 100%; }
      .ot-map-search__input { flex: 1 1 auto; min-inline-size: 0; min-block-size: 2.75rem; padding-block: 0.5rem; padding-inline: 0.75rem; border: 1px solid var(--ot-color-border, #cbd5e1); border-radius: var(--ot-radius-sm, 0.375rem); background: var(--ot-color-surface, #fff); color: var(--ot-color-text, #0f172a); font-size: 0.9375rem; }
      .ot-map-search__clear-btn { min-inline-size: 2.75rem; min-block-size: 2.75rem; border: 1px solid var(--ot-color-border, #cbd5e1); border-radius: var(--ot-radius-sm, 0.375rem); background: var(--ot-color-surface, #fff); color: var(--ot-color-text-muted, #475569); font-size: 1.25rem; cursor: pointer; flex-shrink: 0; }
      .ot-map-search__status, .ot-map-search__ambiguous { margin: 0; font-size: 0.8125rem; color: var(--ot-color-text-muted, #475569); }
      .ot-map-search__feedback { margin: 0; padding-block: 0.5rem; padding-inline: 0.75rem; border-radius: var(--ot-radius-sm, 0.375rem); font-size: 0.8125rem; display: flex; align-items: center; justify-content: space-between; gap: 0.5rem; flex-wrap: wrap; }
      .ot-map-search__feedback--error { background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; }
      .ot-map-search__feedback--empty { background: var(--ot-color-surface-subtle, #f8fafc); border: 1px solid var(--ot-color-border, #cbd5e1); color: var(--ot-color-text-muted, #475569); }
      .ot-map-search__retry-btn { min-block-size: 2rem; padding-block: 0.25rem; padding-inline: 0.625rem; border: 1px solid currentColor; border-radius: var(--ot-radius-sm, 0.375rem); background: transparent; color: inherit; font-size: 0.8125rem; font-weight: 600; cursor: pointer; }
      .ot-map-search__results-wrap { display: flex; flex-direction: column; gap: 0.375rem; }
      .ot-map-search__results { list-style: none; margin: 0; padding: 0; max-block-size: 13rem; overflow-y: auto; border: 1px solid var(--ot-color-border, #cbd5e1); border-radius: var(--ot-radius-sm, 0.375rem); background: var(--ot-color-surface, #fff); }
      .ot-map-search__result-item + .ot-map-search__result-item { border-block-start: 1px solid var(--ot-color-border, #e2e8f0); }
      .ot-map-search__result-btn { inline-size: 100%; min-block-size: 2.75rem; padding-block: 0.5rem; padding-inline: 0.75rem; border: 0; background: transparent; color: var(--ot-color-text, #0f172a); display: flex; flex-direction: column; gap: 0.125rem; text-align: start; cursor: pointer; }
      .ot-map-search__result-btn:hover, .ot-map-search__result-btn--active { background: #ecfdf5; }
      .ot-map-search__result-name { font-size: 0.875rem; font-weight: 600; overflow-wrap: anywhere; }
      .ot-map-search__result-addr { font-size: 0.75rem; color: var(--ot-color-text-muted, #475569); overflow-wrap: anywhere; }
      .ot-map-search__selected { padding: 0.625rem; border-radius: var(--ot-radius-sm, 0.375rem); border: 1px solid #a7f3d0; background: #f0fdf4; display: flex; flex-direction: column; gap: 0.5rem; }
      .ot-map-search__selected-header { display: flex; flex-direction: column; gap: 0.125rem; }
      .ot-map-search__selected-tag { font-size: 0.75rem; color: #166534; font-weight: 600; }
      .ot-map-search__selected-name { font-size: 0.875rem; overflow-wrap: anywhere; }
      .ot-map-search__selected-actions { display: flex; flex-wrap: wrap; gap: 0.5rem; }
      .ot-map-search__action-btn { flex: 1 1 7rem; min-block-size: 2.5rem; padding-block: 0.375rem; padding-inline: 0.625rem; border: 1px solid var(--ot-color-primary, #1b5e20); border-radius: var(--ot-radius-sm, 0.375rem); background: var(--ot-color-surface, #fff); color: var(--ot-color-primary, #1b5e20); font-size: 0.8125rem; font-weight: 600; cursor: pointer; }
    `,
  ],
})
export class MapSearchBarComponent {
  private readonly api = inject(OnTrackApiClient);
  private readonly apiError = inject(ApiErrorService);
  private readonly i18n = inject(I18nService);
  private readonly destroyRef = inject(DestroyRef);

  readonly locationAction = output<MapSearchSelectionEvent>();
  readonly cleared = output<void>();

  private readonly querySignal = signal<string>('');
  private readonly lastQuerySignal = signal<string>('');
  private readonly searchingSignal = signal<boolean>(false);
  private readonly resultsSignal = signal<readonly LocationSearchResultSchema[]>([]);
  private readonly selectedResultSignal = signal<LocationSearchResultSchema | null>(null);
  private readonly errorSignal = signal<SearchErrorState | null>(null);
  private readonly hasCompletedQuerySignal = signal<boolean>(false);

  private readonly searchTrigger$ = new Subject<SearchTriggerEvent>();
  private lastExecutedTerm: string | null = null;

  readonly query = this.querySignal.asReadonly();
  readonly lastQuery = this.lastQuerySignal.asReadonly();
  readonly searching = this.searchingSignal.asReadonly();
  readonly results = this.resultsSignal.asReadonly();
  readonly selectedResult = this.selectedResultSignal.asReadonly();
  readonly error = this.errorSignal.asReadonly();

  readonly showEmptyState = computed<boolean>(
    () =>
      !this.searchingSignal() &&
      this.errorSignal() === null &&
      this.hasCompletedQuerySignal() &&
      this.lastQuerySignal().length > 0 &&
      this.resultsSignal().length === 0,
  );

  constructor() {
    registerMapI18nScope(this.i18n);

    this.searchTrigger$
      .pipe(
        map((event) => ({ term: event.term.trim(), immediate: event.immediate })),
        // Use of(0) (not EMPTY) because RxJS 7 debounce only flushes on duration next().
        debounce((event) => (event.immediate ? of(0) : timer(MAP_SEARCH_DEBOUNCE_MS))),
        filter(
          (event) =>
            event.immediate || event.term.length === 0 || event.term !== this.lastExecutedTerm,
        ),
        switchMap((event) => {
          if (event.term.length === 0) {
            this.lastExecutedTerm = null;
            this.searchingSignal.set(false);
            this.resultsSignal.set([]);
            this.errorSignal.set(null);
            this.hasCompletedQuerySignal.set(false);
            this.lastQuerySignal.set('');
            return EMPTY;
          }

          this.lastExecutedTerm = event.term;
          this.searchingSignal.set(true);
          this.errorSignal.set(null);
          this.lastQuerySignal.set(event.term);

          return this.api
            .searchMapLocations({ q: event.term, lang: this.i18n.language() })
            .pipe(
              tap((response) => {
                this.resultsSignal.set(response.results ?? []);
                this.hasCompletedQuerySignal.set(true);
                this.errorSignal.set(null);
              }),
              catchError((err: unknown) => {
                this.lastExecutedTerm = null;
                const normalized = this.apiError.getNormalizedError(err);
                this.resultsSignal.set([]);
                this.hasCompletedQuerySignal.set(false);
                this.errorSignal.set({
                  status: normalized.status,
                  code: normalized.code,
                  i18nKey: this.resolveErrorI18nKey(normalized.status, normalized.code, normalized.i18nKey),
                  retryAfterSeconds: normalized.retryAfterSeconds,
                });
                return EMPTY;
              }),
              finalize(() => {
                this.searchingSignal.set(false);
              }),
            );
        }),
        takeUntilDestroyed(this.destroyRef),
      )
      .subscribe();
  }

  onQueryInput(event: Event): void {
    const target = event.target as HTMLInputElement | null;
    const value = target?.value ?? '';
    this.querySignal.set(value);
    if (value.trim().length === 0) {
      this.lastExecutedTerm = null;
      this.searchTrigger$.next({ term: '', immediate: true });
      return;
    }
    this.searchTrigger$.next({ term: value, immediate: false });
  }

  onEnterSubmit(event: Event): void {
    event.preventDefault();
    const trimmed = this.querySignal().trim();
    if (trimmed.length > 0) {
      this.searchTrigger$.next({ term: trimmed, immediate: true });
    }
  }

  retrySearch(): void {
    const trimmed = this.querySignal().trim();
    if (trimmed.length > 0) {
      this.searchTrigger$.next({ term: trimmed, immediate: true });
    }
  }

  selectResult(result: LocationSearchResultSchema): void {
    this.selectedResultSignal.set(result);
    this.locationAction.emit({ result, action: 'focus' });
  }

  emitEndpointAction(action: 'set_start' | 'set_finish'): void {
    const selected = this.selectedResultSignal();
    if (!selected) {
      return;
    }
    this.locationAction.emit({ result: selected, action });
  }

  isSelected(item: LocationSearchResultSchema): boolean {
    return this.selectedResultSignal()?.place_id === item.place_id;
  }

  clear(): void {
    this.lastExecutedTerm = null;
    this.querySignal.set('');
    this.lastQuerySignal.set('');
    this.resultsSignal.set([]);
    this.selectedResultSignal.set(null);
    this.errorSignal.set(null);
    this.hasCompletedQuerySignal.set(false);
    this.searchingSignal.set(false);
    this.searchTrigger$.next({ term: '', immediate: true });
    this.cleared.emit();
  }

  private resolveErrorI18nKey(status: number, code: string, normalizedKey: string): string {
    let candidate = normalizedKey;
    if (status === 429 && normalizedKey === 'shared.errors.RATE_LIMITED_RETRY') {
      candidate = normalizedKey;
    } else if (
      code === 'GEOCODING_PROVIDER_QUOTA' ||
      code === 'GEOCODING_PROVIDER_ERROR' ||
      code === 'RATE_LIMITED'
    ) {
      candidate = normalizedKey;
    } else if (status === 429) {
      candidate = 'map.search.errorRateLimited';
    } else if (status === 503 || status === 0) {
      candidate = 'map.search.errorUnavailable';
    }
    return this.i18n.hasKey(candidate) ? candidate : FALLBACK_ERROR_I18N_KEY;
  }
}
