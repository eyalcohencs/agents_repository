import {
  ChangeDetectionStrategy,
  Component,
  HostListener,
  computed,
  input,
  output,
} from '@angular/core';
import { OtDirDirective, OtTranslatePipe } from '../../../core/i18n';

let nextDialogInstanceId = 1;

@Component({
  selector: 'ot-dialog',
  standalone: true,
  imports: [OtTranslatePipe, OtDirDirective],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    @if (open()) {
      <div class="ot-dialog-container" otDir>
        <button
          type="button"
          class="ot-dialog-backdrop"
          [attr.aria-label]="'shared.dialog.close' | otTranslate"
          (click)="handleBackdropClick()"
        ></button>

        <section
          class="ot-dialog-panel"
          [class.ot-dialog-panel--mobile-fullscreen]="mobileFullScreen()"
          role="dialog"
          aria-modal="true"
          [attr.aria-labelledby]="hasTitle() ? titleElementId : null"
          [attr.aria-describedby]="hasDescription() ? descriptionElementId : null"
          tabindex="-1"
        >
          <header class="ot-dialog-header">
            @if (hasTitle()) {
              <h2 class="ot-dialog-title" [id]="titleElementId">
                @if (titleKey()) {
                  {{ titleKey() | otTranslate }}
                } @else {
                  {{ title() }}
                }
              </h2>
            }
            @if (showCloseButton()) {
              <button
                type="button"
                class="ot-dialog-close"
                [attr.aria-label]="'shared.dialog.close' | otTranslate"
                (click)="requestClose('button')"
              >
                <span aria-hidden="true">&times;</span>
              </button>
            }
          </header>

          @if (hasDescription()) {
            <p class="ot-dialog-description" [id]="descriptionElementId">
              @if (descriptionKey()) {
                {{ descriptionKey() | otTranslate }}
              } @else {
                {{ description() }}
              }
            </p>
          }

          <div class="ot-dialog-body">
            <ng-content />
          </div>

          <footer class="ot-dialog-actions">
            <ng-content select="[otDialogActions]" />
          </footer>
        </section>
      </div>
    }
  `,
  styles: [
    `
      .ot-dialog-container {
        position: fixed;
        inset: 0;
        z-index: 1100;
        display: flex;
        align-items: center;
        justify-content: center;
        padding: 1rem;
      }

      .ot-dialog-backdrop {
        position: fixed;
        inset: 0;
        border: 0;
        padding: 0;
        background-color: rgba(15, 23, 42, 0.6);
        cursor: default;
      }

      .ot-dialog-panel {
        position: relative;
        z-index: 1;
        inline-size: min(100%, 34rem);
        max-block-size: 90dvh;
        display: flex;
        flex-direction: column;
        background-color: var(--ot-color-surface, #ffffff);
        color: var(--ot-color-text, #0f172a);
        border-radius: var(--ot-radius-lg, 0.75rem);
        box-shadow: 0 20px 45px rgba(15, 23, 42, 0.3);
        overflow: hidden;
        text-align: start;
      }

      .ot-dialog-header {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 0.75rem;
        padding-block: 1rem;
        padding-inline: 1.25rem;
        border-block-end: 1px solid var(--ot-color-border, #cbd5e1);
      }

      .ot-dialog-title {
        margin: 0;
        font-size: 1.125rem;
        font-weight: 600;
      }

      .ot-dialog-close {
        min-inline-size: 2.5rem;
        min-block-size: 2.5rem;
        border: 0;
        border-radius: var(--ot-radius-sm, 0.375rem);
        background: transparent;
        color: var(--ot-color-text-muted, #475569);
        font-size: 1.5rem;
        line-height: 1;
        cursor: pointer;
      }

      .ot-dialog-description {
        margin: 0;
        padding-block-start: 0.75rem;
        padding-inline: 1.25rem;
        color: var(--ot-color-text-muted, #475569);
        font-size: 0.9375rem;
      }

      .ot-dialog-body {
        padding-block: 1rem;
        padding-inline: 1.25rem;
        overflow-y: auto;
        flex: 1 1 auto;
      }

      .ot-dialog-actions {
        display: flex;
        justify-content: flex-end;
        flex-wrap: wrap;
        gap: 0.5rem;
        padding-block: 0.75rem;
        padding-inline: 1.25rem;
        border-block-start: 1px solid var(--ot-color-border, #cbd5e1);
      }

      .ot-dialog-actions:empty {
        display: none;
      }

      @media (max-width: 640px) {
        .ot-dialog-container {
          padding: 0;
        }

        .ot-dialog-panel--mobile-fullscreen {
          inline-size: 100%;
          block-size: 100dvh;
          max-block-size: 100dvh;
          border-radius: 0;
        }
      }
    `,
  ],
})
export class OtDialogComponent {
  private readonly instanceId = nextDialogInstanceId++;

  readonly open = input<boolean>(false);
  readonly title = input<string | undefined>(undefined);
  readonly titleKey = input<string | undefined>(undefined);
  readonly description = input<string | undefined>(undefined);
  readonly descriptionKey = input<string | undefined>(undefined);
  readonly closeOnEscape = input<boolean>(true);
  readonly closeOnBackdrop = input<boolean>(true);
  readonly showCloseButton = input<boolean>(true);
  readonly mobileFullScreen = input<boolean>(true);

  readonly closed = output<'escape' | 'backdrop' | 'button'>();

  readonly titleElementId = `ot-dialog-title-${this.instanceId}`;
  readonly descriptionElementId = `ot-dialog-desc-${this.instanceId}`;

  readonly hasTitle = computed<boolean>(() => Boolean(this.titleKey() || this.title()));
  readonly hasDescription = computed<boolean>(() =>
    Boolean(this.descriptionKey() || this.description()),
  );

  @HostListener('document:keydown.escape')
  onEscapeKey(): void {
    if (this.open() && this.closeOnEscape()) {
      this.requestClose('escape');
    }
  }

  handleBackdropClick(): void {
    if (this.closeOnBackdrop()) {
      this.requestClose('backdrop');
    }
  }

  requestClose(reason: 'escape' | 'backdrop' | 'button'): void {
    this.closed.emit(reason);
  }
}
