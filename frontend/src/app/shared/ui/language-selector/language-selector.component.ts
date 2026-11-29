import { ChangeDetectionStrategy, Component, inject } from '@angular/core';
import { I18nService, OtTranslatePipe } from '../../../core/i18n';
import type { SupportedLanguage } from '../../contracts';

@Component({
  selector: 'ot-language-selector',
  standalone: true,
  imports: [OtTranslatePipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <div
      class="ot-language-selector"
      role="group"
      [attr.aria-label]="'shared.nav.languageSwitcherLabel' | otTranslate"
    >
      <button
        type="button"
        class="ot-language-selector__btn"
        [class.ot-language-selector__btn--active]="language() === 'he'"
        [attr.aria-pressed]="language() === 'he'"
        [attr.aria-label]="'shared.language.switchToHe' | otTranslate"
        (click)="select('he')"
      >
        {{ 'shared.language.he' | otTranslate }}
      </button>
      <span class="ot-language-selector__divider" aria-hidden="true">/</span>
      <button
        type="button"
        class="ot-language-selector__btn"
        [class.ot-language-selector__btn--active]="language() === 'en'"
        [attr.aria-pressed]="language() === 'en'"
        [attr.aria-label]="'shared.language.switchToEn' | otTranslate"
        (click)="select('en')"
      >
        {{ 'shared.language.en' | otTranslate }}
      </button>
    </div>
  `,
  styles: [
    `
      .ot-language-selector {
        display: inline-flex;
        align-items: center;
        gap: 0.125rem;
        padding-block: 0.125rem;
        padding-inline: 0.25rem;
        border: 1px solid var(--ot-color-border, #cbd5e1);
        border-radius: var(--ot-radius-sm, 0.375rem);
        background-color: var(--ot-color-surface, #ffffff);
      }

      .ot-language-selector__btn {
        min-block-size: 2.25rem;
        min-inline-size: 2.25rem;
        padding-block: 0.25rem;
        padding-inline: 0.5rem;
        border: 0;
        border-radius: calc(var(--ot-radius-sm, 0.375rem) - 2px);
        background: transparent;
        color: var(--ot-color-text-muted, #475569);
        font-size: 0.875rem;
        font-weight: 500;
        cursor: pointer;
      }

      .ot-language-selector__btn.ot-language-selector__btn--active {
        background-color: var(--ot-color-primary, #1b5e20);
        color: #ffffff;
        font-weight: 600;
      }

      .ot-language-selector__divider {
        color: var(--ot-color-border, #cbd5e1);
        font-size: 0.75rem;
        user-select: none;
      }
    `,
  ],
})
export class OtLanguageSelectorComponent {
  private readonly i18n = inject(I18nService);

  readonly language = this.i18n.language;

  select(language: SupportedLanguage): void {
    this.i18n.setLanguage(language);
  }
}
