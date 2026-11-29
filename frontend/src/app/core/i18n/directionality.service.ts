import { DestroyRef, Injectable, inject } from '@angular/core';
import { Subject, distinctUntilChanged, skip, type Observable } from 'rxjs';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import type { TextDirection } from '../../shared/contracts';
import { I18nService } from './i18n.service';

/**
 * Angular CDK Directionality-compatible service (`value`, `valueSignal`, `change`)
 * driven dynamically by `I18nService` for zero-reload RTL/LTR switching (AC-109).
 */
@Injectable({ providedIn: 'root' })
export class OtDirectionality {
  private readonly i18n = inject(I18nService);
  private readonly destroyRef = inject(DestroyRef);
  private readonly changeSubject = new Subject<TextDirection>();

  readonly valueSignal = this.i18n.direction;
  readonly change: Observable<TextDirection> = this.changeSubject.asObservable();

  constructor() {
    this.i18n.direction$
      .pipe(distinctUntilChanged(), skip(1), takeUntilDestroyed(this.destroyRef))
      .subscribe((dir) => {
        this.changeSubject.next(dir);
      });
  }

  get value(): TextDirection {
    return this.valueSignal();
  }
}
