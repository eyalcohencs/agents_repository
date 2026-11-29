import { Injectable, signal } from '@angular/core';
import { Subject, type Observable } from 'rxjs';

export interface OtDialogConfig<TData = unknown> {
  readonly id?: string;
  readonly titleKey?: string;
  readonly title?: string;
  readonly descriptionKey?: string;
  readonly description?: string;
  readonly closeOnBackdrop?: boolean;
  readonly closeOnEscape?: boolean;
  readonly mobileFullScreen?: boolean;
  readonly data?: TData;
}

export interface OtDialogEntry<TData = unknown, TResult = unknown> {
  readonly id: string;
  readonly config: OtDialogConfig<TData>;
  readonly ref: OtDialogRef<TResult>;
}

export class OtDialogRef<TResult = unknown> {
  private readonly closedSubject = new Subject<TResult | undefined>();
  private isClosed = false;

  readonly afterClosed$: Observable<TResult | undefined> = this.closedSubject.asObservable();

  constructor(
    readonly id: string,
    private readonly onClose: (id: string, result?: TResult) => void,
  ) {}

  close(result?: TResult): void {
    if (this.isClosed) {
      return;
    }
    this.isClosed = true;
    this.onClose(this.id, result);
    this.closedSubject.next(result);
    this.closedSubject.complete();
  }
}

@Injectable({ providedIn: 'root' })
export class OtDialogService {
  private nextId = 1;
  private readonly dialogsSignal = signal<readonly OtDialogEntry[]>([]);

  readonly dialogs = this.dialogsSignal.asReadonly();

  open<TData = unknown, TResult = unknown>(
    config: OtDialogConfig<TData>,
  ): OtDialogRef<TResult> {
    const id = config.id ?? `ot-dialog-${this.nextId++}`;
    const ref = new OtDialogRef<TResult>(id, (dialogId) => {
      this.dialogsSignal.update((entries) => entries.filter((entry) => entry.id !== dialogId));
    });

    const entry: OtDialogEntry<TData, TResult> = {
      id,
      config,
      ref,
    };

    this.dialogsSignal.update((entries) => [...entries, entry as OtDialogEntry]);
    return ref;
  }

  close(id: string, result?: unknown): void {
    const entry = this.dialogsSignal().find((item) => item.id === id);
    entry?.ref.close(result);
  }

  closeAll(): void {
    const entries = [...this.dialogsSignal()];
    for (const entry of entries) {
      entry.ref.close(undefined);
    }
  }
}
