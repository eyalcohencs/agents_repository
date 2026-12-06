import { ChangeDetectionStrategy, Component, inject, input } from '@angular/core';
import { RouterLink } from '@angular/router';
import { I18nService, OtDirDirective, OtTranslatePipe } from '../../core/i18n';
import { OtLanguageSelectorComponent } from '../../shared/ui';
import { registerAuthI18nScope } from '../auth/auth-i18n';

@Component({
  selector: 'ot-not-found-page',
  standalone: true,
  imports: [RouterLink, OtDirDirective, OtTranslatePipe, OtLanguageSelectorComponent],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <section class="ot-not-found-page" otDir data-testid="not-found-page">
      <div class="ot-not-found-card">
        @if (showLanguageSelector()) {
          <div class="ot-not-found-card__lang">
            <ot-language-selector data-testid="not-found-language-selector" />
          </div>
        }

        <p class="ot-not-found-code" aria-hidden="true">{{ 'auth.notFound.code' | otTranslate }}</p>
        <h1 class="ot-not-found-title" data-testid="not-found-title">
          {{ 'auth.notFound.title' | otTranslate }}
        </h1>
        <p class="ot-not-found-description" data-testid="not-found-description">
          {{ 'auth.notFound.description' | otTranslate }}
        </p>

        <a class="ot-not-found-home" routerLink="/" data-testid="not-found-home-link">
          {{ 'auth.notFound.returnHome' | otTranslate }}
        </a>
      </div>
    </section>
  `,
  styles: [
    `
      .ot-not-found-page {
        display: flex;
        justify-content: center;
        align-items: center;
        padding-block: 2.5rem;
        padding-inline: 1rem;
        inline-size: 100%;
        box-sizing: border-box;
      }

      .ot-not-found-card {
        inline-size: 100%;
        max-inline-size: 28rem;
        background-color: var(--ot-color-surface, #ffffff);
        border: 1px solid var(--ot-color-border, #cbd5e1);
        border-radius: var(--ot-radius-lg, 0.75rem);
        padding-block: 2rem;
        padding-inline: 1.5rem;
        box-sizing: border-box;
        display: flex;
        flex-direction: column;
        align-items: center;
        text-align: center;
        gap: 0.75rem;
      }

      .ot-not-found-card__lang {
        align-self: flex-end;
      }

      .ot-not-found-code {
        margin: 0;
        font-size: 3rem;
        font-weight: 800;
        line-height: 1;
        color: var(--ot-color-primary, #1b5e20);
      }

      .ot-not-found-title {
        margin: 0;
        font-size: 1.5rem;
        color: var(--ot-color-text, #0f172a);
      }

      .ot-not-found-description {
        margin: 0;
        font-size: 0.9375rem;
        color: var(--ot-color-text-muted, #475569);
      }

      .ot-not-found-home {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        min-block-size: var(--ot-touch-target-min, 2.75rem);
        padding-block: 0.5rem;
        padding-inline: 1.25rem;
        margin-block-start: 0.5rem;
        border-radius: var(--ot-radius-sm, 0.375rem);
        background-color: var(--ot-color-primary, #1b5e20);
        color: #ffffff;
        font-weight: 600;
        text-decoration: none;
      }
    `,
  ],
})
export class NotFoundPageComponent {
  private readonly i18n = inject(I18nService);

  readonly showLanguageSelector = input<boolean, boolean | undefined>(true, {
    transform: (value) => value ?? true,
  });

  constructor() {
    registerAuthI18nScope(this.i18n);
  }
}
