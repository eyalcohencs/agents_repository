import { ChangeDetectionStrategy, Component, inject } from '@angular/core';
import { RouterLink, RouterLinkActive, RouterOutlet } from '@angular/router';
import { I18nService, OtDirDirective, OtTranslatePipe } from '../../core';
import { registerAdminI18nScope } from './admin-i18n';

interface AdminTabItem {
  readonly path: string;
  readonly labelKey: string;
  readonly testId: string;
}

const ADMIN_TABS: readonly AdminTabItem[] = [
  { path: 'config', labelKey: 'admin.shell.tabs.config', testId: 'admin-tab-config' },
  { path: 'map', labelKey: 'admin.shell.tabs.map', testId: 'admin-tab-map' },
  { path: 'users', labelKey: 'admin.shell.tabs.users', testId: 'admin-tab-users' },
  { path: 'imports', labelKey: 'admin.shell.tabs.imports', testId: 'admin-tab-imports' },
  { path: 'playground', labelKey: 'admin.shell.tabs.playground', testId: 'admin-tab-playground' },
];

@Component({
  selector: 'ot-admin-shell',
  standalone: true,
  imports: [RouterLink, RouterLinkActive, RouterOutlet, OtDirDirective, OtTranslatePipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <div class="ot-admin-shell" otDir data-testid="admin-shell">
      <header class="ot-admin-shell__header">
        <div class="ot-admin-shell__heading">
          <h1 class="ot-admin-shell__title">{{ 'admin.shell.title' | otTranslate }}</h1>
          <p class="ot-admin-shell__subtitle">{{ 'admin.shell.subtitle' | otTranslate }}</p>
        </div>

        <nav
          class="ot-admin-shell__nav"
          [attr.aria-label]="'admin.shell.navLabel' | otTranslate"
          data-testid="admin-nav"
        >
          @for (tab of tabs; track tab.path) {
            <a
              class="ot-admin-tab"
              [routerLink]="tab.path"
              routerLinkActive="ot-admin-tab--active"
              [attr.data-testid]="tab.testId"
            >
              {{ tab.labelKey | otTranslate }}
            </a>
          }
        </nav>
      </header>

      <section class="ot-admin-shell__content" data-testid="admin-content">
        <router-outlet />
      </section>
    </div>
  `,
  styles: [
    `
      :host {
        display: block;
        inline-size: 100%;
      }

      .ot-admin-shell {
        display: flex;
        flex-direction: column;
        gap: var(--ot-space-4, 1rem);
        inline-size: 100%;
        max-inline-size: 80rem;
        margin-inline: auto;
        padding-block: var(--ot-space-4, 1rem);
        padding-inline: var(--ot-space-4, 1rem);
        box-sizing: border-box;
      }

      .ot-admin-shell__header {
        display: flex;
        flex-direction: column;
        gap: var(--ot-space-3, 0.75rem);
        border-block-end: 1px solid var(--ot-color-border, #cbd5e1);
        padding-block-end: var(--ot-space-3, 0.75rem);
      }

      .ot-admin-shell__heading {
        text-align: start;
      }

      .ot-admin-shell__title {
        margin: 0;
        font-size: 1.5rem;
        font-weight: 700;
        color: var(--ot-color-text, #0f172a);
      }

      .ot-admin-shell__subtitle {
        margin-block-start: var(--ot-space-1, 0.25rem);
        margin-block-end: 0;
        font-size: 0.9375rem;
        color: var(--ot-color-text-muted, #475569);
      }

      .ot-admin-shell__nav {
        display: flex;
        flex-wrap: wrap;
        gap: var(--ot-space-2, 0.5rem);
      }

      .ot-admin-tab {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        min-block-size: var(--ot-touch-target-min, 2.75rem);
        padding-block: var(--ot-space-2, 0.5rem);
        padding-inline: var(--ot-space-4, 1rem);
        border-radius: var(--ot-radius-sm, 0.375rem);
        border: 1px solid var(--ot-color-border, #cbd5e1);
        background-color: var(--ot-color-surface, #ffffff);
        color: var(--ot-color-text, #0f172a);
        font-size: 0.9375rem;
        font-weight: 500;
        text-decoration: none;
        transition: background-color 120ms ease, border-color 120ms ease;
      }

      .ot-admin-tab:hover {
        background-color: var(--ot-color-surface-subtle, #f1f5f9);
      }

      .ot-admin-tab:focus-visible {
        outline: 2px solid var(--ot-color-primary, #1b5e20);
        outline-offset: 2px;
      }

      .ot-admin-tab.ot-admin-tab--active {
        background-color: var(--ot-color-primary, #1b5e20);
        border-color: var(--ot-color-primary, #1b5e20);
        color: #ffffff;
      }

      .ot-admin-shell__content {
        min-inline-size: 0;
      }

      @media (max-width: 640px) {
        .ot-admin-shell {
          padding-inline: var(--ot-space-3, 0.75rem);
        }

        .ot-admin-tab {
          flex: 1 1 auto;
        }
      }
    `,
  ],
})
export class AdminShellComponent {
  readonly tabs = ADMIN_TABS;

  constructor() {
    registerAdminI18nScope(inject(I18nService));
  }
}
