import { ChangeDetectionStrategy, Component, computed, input, output, signal } from '@angular/core';
import { OtTranslatePipe } from '../../../core/i18n';
import type { ComingSoonFeatureKey } from '../../contracts';

@Component({
  selector: 'ot-coming-soon',
  standalone: true,
  imports: [OtTranslatePipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <span class="ot-coming-soon" [attr.data-feature]="featureKey()">
      <button
        type="button"
        class="ot-coming-soon__trigger"
        [class]="'ot-coming-soon__trigger ot-coming-soon__trigger--' + variant()"
        [attr.aria-expanded]="tooltipOpen()"
        [attr.aria-controls]="tooltipId()"
        [attr.title]="descriptionKey() | otTranslate"
        (click)="toggleTooltip()"
        (keydown.escape)="closeTooltip()"
      >
        <span class="ot-coming-soon__label">{{ labelKey() | otTranslate }}</span>
        <span class="ot-coming-soon__pill">{{ 'shared.comingSoon.badge' | otTranslate }}</span>
      </button>

      @if (tooltipOpen()) {
        <div
          class="ot-coming-soon__tooltip"
          role="status"
          aria-live="polite"
          [id]="tooltipId()"
        >
          <span class="ot-coming-soon__tooltip-text">{{ descriptionKey() | otTranslate }}</span>
        </div>
      }
    </span>
  `,
  styles: [
    `
      .ot-coming-soon {
        position: relative;
        display: inline-flex;
        align-items: center;
      }

      .ot-coming-soon__trigger {
        display: inline-flex;
        align-items: center;
        gap: 0.375rem;
        min-block-size: 2.5rem;
        padding-block: 0.25rem;
        padding-inline: 0.625rem;
        border-radius: var(--ot-radius-sm, 0.375rem);
        border: 1px dashed var(--ot-color-border, #cbd5e1);
        background-color: var(--ot-color-surface-subtle, #f1f5f9);
        color: var(--ot-color-text-muted, #475569);
        font-size: 0.875rem;
        font-weight: 500;
        cursor: pointer;
      }

      .ot-coming-soon__trigger:focus-visible {
        outline: 2px solid var(--ot-color-primary, #1b5e20);
        outline-offset: 2px;
      }

      .ot-coming-soon__trigger--nav-item {
        background: transparent;
        border-color: transparent;
      }

      .ot-coming-soon__pill {
        padding-block: 0.125rem;
        padding-inline: 0.375rem;
        border-radius: 999px;
        background-color: #e2e8f0;
        color: #334155;
        font-size: 0.75rem;
        font-weight: 600;
      }

      .ot-coming-soon__tooltip {
        position: absolute;
        inset-block-start: calc(100% + 0.375rem);
        inset-inline-start: 0;
        z-index: 600;
        min-inline-size: 14rem;
        max-inline-size: 20rem;
        padding-block: 0.5rem;
        padding-inline: 0.75rem;
        border-radius: var(--ot-radius-sm, 0.375rem);
        background-color: #0f172a;
        color: #ffffff;
        font-size: 0.8125rem;
        text-align: start;
        box-shadow: 0 4px 12px rgba(15, 23, 42, 0.25);
      }
    `,
  ],
})
export class OtComingSoonComponent {
  readonly featureKey = input.required<ComingSoonFeatureKey>();
  readonly tooltipKey = input<string | undefined>(undefined);
  readonly variant = input<'button' | 'nav-item' | 'inline'>('button');

  readonly activated = output<ComingSoonFeatureKey>();

  private readonly tooltipOpenSignal = signal<boolean>(false);

  readonly tooltipOpen = this.tooltipOpenSignal.asReadonly();
  readonly labelKey = computed(() => `shared.comingSoon.${this.featureKey()}.label`);
  readonly descriptionKey = computed(
    () => this.tooltipKey() ?? `shared.comingSoon.${this.featureKey()}.description`,
  );
  readonly tooltipId = computed(() => `ot-coming-soon-tip-${this.featureKey()}`);

  toggleTooltip(): void {
    this.tooltipOpenSignal.update((open) => !open);
    this.activated.emit(this.featureKey());
  }

  closeTooltip(): void {
    this.tooltipOpenSignal.set(false);
  }
}
