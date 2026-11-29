import { ChangeDetectionStrategy, Component, computed, inject, input } from '@angular/core';
import { OtTranslatePipe } from '../../../core/i18n';
import { LoadingOverlayService } from '../../../core/loading';

@Component({
  selector: 'ot-loading-overlay',
  standalone: true,
  imports: [OtTranslatePipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    @if (effectiveActive()) {
      <div
        class="ot-loading-overlay"
        role="status"
        aria-live="polite"
        aria-busy="true"
      >
        <div class="ot-loading-overlay__box">
          <span class="ot-loading-overlay__spinner" aria-hidden="true"></span>
          <span class="ot-loading-overlay__text">
            {{ effectiveMessageKey() | otTranslate }}
          </span>
        </div>
      </div>
    }
  `,
  styles: [
    `
      .ot-loading-overlay {
        position: fixed;
        inset: 0;
        z-index: 1000;
        display: flex;
        align-items: center;
        justify-content: center;
        background-color: rgba(15, 23, 42, 0.72);
        pointer-events: all;
      }

      .ot-loading-overlay__box {
        display: flex;
        flex-direction: column;
        align-items: center;
        gap: 0.75rem;
        padding-block: 1.5rem;
        padding-inline: 2rem;
        border-radius: var(--ot-radius-md, 0.5rem);
        background-color: rgba(15, 23, 42, 0.9);
        color: #ffffff;
      }

      .ot-loading-overlay__spinner {
        inline-size: 2.5rem;
        block-size: 2.5rem;
        border: 4px solid rgba(255, 255, 255, 0.3);
        border-block-start-color: #ffffff;
        border-radius: 50%;
        animation: ot-spin 0.8s linear infinite;
      }

      .ot-loading-overlay__text {
        font-size: 1rem;
        font-weight: 500;
      }

      @keyframes ot-spin {
        to {
          transform: rotate(360deg);
        }
      }
    `,
  ],
})
export class OtLoadingOverlayComponent {
  private readonly loadingService = inject(LoadingOverlayService);

  readonly activeOverride = input<boolean | undefined>(undefined);
  readonly messageKeyOverride = input<string | undefined>(undefined);

  readonly effectiveActive = computed<boolean>(
    () => this.activeOverride() ?? this.loadingService.active(),
  );

  readonly effectiveMessageKey = computed<string>(
    () => this.messageKeyOverride() ?? this.loadingService.messageKey(),
  );
}
