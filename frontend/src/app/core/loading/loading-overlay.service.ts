import { Injectable, computed, signal } from '@angular/core';
import { Observable, defer, finalize } from 'rxjs';
import type { LoadingOverlayState } from '../../shared/contracts';

const DEFAULT_LOADING_MESSAGE_KEY = 'shared.loading.default';

interface LoadingEntry {
  readonly id: number;
  readonly messageKey: string;
}

/**
 * Explicit ref-counted loading overlay service restricted to FR-015 / AC-49 operations
 * (`Create Track`, `Load all tracks`, `Load all points`).
 * Never auto-attached to auth or batch HTTP interceptors.
 */
@Injectable({ providedIn: 'root' })
export class LoadingOverlayService {
  private nextEntryId = 1;
  private readonly entriesSignal = signal<readonly LoadingEntry[]>([]);

  readonly state = computed<LoadingOverlayState>(() => {
    const entries = this.entriesSignal();
    const active = entries.length > 0;
    return {
      active,
      messageKey: active ? entries[entries.length - 1].messageKey : DEFAULT_LOADING_MESSAGE_KEY,
    };
  });

  readonly active = computed(() => this.state().active);
  readonly messageKey = computed(() => this.state().messageKey ?? DEFAULT_LOADING_MESSAGE_KEY);

  show(messageKey: string = DEFAULT_LOADING_MESSAGE_KEY): () => void {
    const id = this.nextEntryId++;
    let released = false;
    this.entriesSignal.update((entries) => [...entries, { id, messageKey }]);

    return () => {
      if (released) {
        return;
      }
      released = true;
      this.entriesSignal.update((entries) => entries.filter((entry) => entry.id !== id));
    };
  }

  hide(): void {
    this.entriesSignal.update((entries) => (entries.length > 0 ? entries.slice(0, -1) : entries));
  }

  reset(): void {
    this.entriesSignal.set([]);
  }

  track<T>(source$: Observable<T>, messageKey?: string): Observable<T> {
    return defer(() => {
      const release = this.show(messageKey);
      return source$.pipe(finalize(release));
    });
  }
}
