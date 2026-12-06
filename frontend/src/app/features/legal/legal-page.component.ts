import { ChangeDetectionStrategy, Component, computed, inject, input } from '@angular/core';
import { RouterLink } from '@angular/router';
import { I18nService, OtDirDirective, OtTranslatePipe } from '../../core/i18n';
import { OtLanguageSelectorComponent } from '../../shared/ui';
import { registerAuthI18nScope } from '../auth/auth-i18n';
import { LEGAL_CONTENT, hasPlaceholderLegalContent } from './legal-content';

@Component({
  selector: 'ot-legal-page',
  standalone: true,
  imports: [RouterLink, OtDirDirective, OtTranslatePipe, OtLanguageSelectorComponent],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <article class="ot-legal-page" otDir data-testid="legal-page">
      <div class="ot-legal-card">
        <header class="ot-legal-header">
          <div class="ot-legal-header__top">
            <a
              class="ot-legal-back"
              routerLink="/login"
              data-testid="legal-back-to-login-top"
            >
              {{ 'auth.legal.backToLogin' | otTranslate }}
            </a>
            @if (showLanguageSelector()) {
              <ot-language-selector data-testid="legal-language-selector" />
            }
          </div>

          <h1 class="ot-legal-title" data-testid="legal-title">{{ legalDoc().title }}</h1>
          <p class="ot-legal-intro" data-testid="legal-intro">{{ legalDoc().intro }}</p>
        </header>

        @if (isPlaceholder()) {
          <div
            class="ot-legal-draft-notice"
            role="note"
            data-testid="legal-draft-notice"
          >
            {{ 'auth.legal.draftNotice' | otTranslate }}
          </div>
        }

        <ol class="ot-legal-sections" data-testid="legal-sections-list">
          @for (section of legalDoc().sections; track section.id) {
            <li
              class="ot-legal-section"
              [attr.id]="'legal-section-' + section.id"
              [attr.data-section-id]="section.id"
              data-testid="legal-section-item"
            >
              <h2 class="ot-legal-section__title">
                <span class="ot-legal-section__num">{{ section.number }}.</span>
                {{ section.title }}
              </h2>
              <p class="ot-legal-section__body">{{ section.body }}</p>
            </li>
          }
        </ol>

        <footer class="ot-legal-footer">
          <a
            class="ot-legal-back-btn"
            routerLink="/login"
            data-testid="legal-back-to-login"
          >
            {{ 'auth.legal.backToLogin' | otTranslate }}
          </a>
        </footer>
      </div>
    </article>
  `,
  styles: [
    `
      .ot-legal-page {
        display: flex;
        justify-content: center;
        padding-block: 1.5rem;
        padding-inline: 1rem;
        inline-size: 100%;
        box-sizing: border-box;
      }

      .ot-legal-card {
        inline-size: 100%;
        max-inline-size: 52rem;
        background-color: var(--ot-color-surface, #ffffff);
        border: 1px solid var(--ot-color-border, #cbd5e1);
        border-radius: var(--ot-radius-lg, 0.75rem);
        padding-block: 1.5rem;
        padding-inline: 1.25rem;
        box-sizing: border-box;
        display: flex;
        flex-direction: column;
        gap: 1.25rem;
        text-align: start;
      }

      .ot-legal-header {
        display: flex;
        flex-direction: column;
        gap: 0.75rem;
      }

      .ot-legal-header__top {
        display: flex;
        align-items: center;
        justify-content: space-between;
        flex-wrap: wrap;
        gap: 0.75rem;
      }

      .ot-legal-back {
        color: var(--ot-color-primary, #1b5e20);
        font-size: 0.875rem;
        font-weight: 600;
        text-decoration: underline;
      }

      .ot-legal-title {
        margin: 0;
        font-size: 1.5rem;
        color: var(--ot-color-text, #0f172a);
      }

      .ot-legal-intro {
        margin: 0;
        font-size: 0.9375rem;
        line-height: 1.6;
        color: var(--ot-color-text-muted, #475569);
      }

      .ot-legal-draft-notice {
        padding-block: 0.625rem;
        padding-inline: 0.875rem;
        border-radius: var(--ot-radius-sm, 0.375rem);
        background-color: var(--ot-color-warning-bg, #fef3c7);
        color: var(--ot-color-warning, #92400e);
        border: 1px solid #fcd34d;
        font-size: 0.8125rem;
      }

      .ot-legal-sections {
        list-style: none;
        margin: 0;
        padding: 0;
        display: flex;
        flex-direction: column;
        gap: 1rem;
      }

      .ot-legal-section {
        padding-block: 0.875rem;
        padding-inline: 1rem;
        border-inline-start: 3px solid var(--ot-color-primary, #1b5e20);
        background-color: var(--ot-color-surface-subtle, #f1f5f9);
        border-radius: var(--ot-radius-sm, 0.375rem);
      }

      .ot-legal-section__title {
        margin-block: 0 0.375rem;
        font-size: 1rem;
        color: var(--ot-color-text, #0f172a);
      }

      .ot-legal-section__num {
        color: var(--ot-color-primary, #1b5e20);
        margin-inline-end: 0.25rem;
      }

      .ot-legal-section__body {
        margin: 0;
        font-size: 0.9375rem;
        line-height: 1.6;
        color: var(--ot-color-text, #0f172a);
      }

      .ot-legal-footer {
        display: flex;
        justify-content: flex-start;
        padding-block-start: 0.5rem;
        border-block-start: 1px solid var(--ot-color-border, #cbd5e1);
      }

      .ot-legal-back-btn {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        min-block-size: var(--ot-touch-target-min, 2.75rem);
        padding-block: 0.5rem;
        padding-inline: 1rem;
        border-radius: var(--ot-radius-sm, 0.375rem);
        background-color: var(--ot-color-primary, #1b5e20);
        color: #ffffff;
        font-weight: 600;
        text-decoration: none;
      }
    `,
  ],
})
export class LegalPageComponent {
  private readonly i18n = inject(I18nService);

  readonly showLanguageSelector = input<boolean, boolean | undefined>(true, {
    transform: (value) => value ?? true,
  });

  readonly legalDoc = computed(() => LEGAL_CONTENT[this.i18n.language()]);
  readonly isPlaceholder = computed(() => hasPlaceholderLegalContent(LEGAL_CONTENT));

  constructor() {
    registerAuthI18nScope(this.i18n);
  }
}
