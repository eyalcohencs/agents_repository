import { ChangeDetectionStrategy, Component, inject } from '@angular/core';
import { RouterLink, RouterLinkActive } from '@angular/router';
import { OtComingSoonComponent } from '../../shared/ui/coming-soon/coming-soon.component';
import { OtContributionBadgeComponent } from '../../shared/ui/contribution-badge/contribution-badge.component';
import { OtLanguageSelectorComponent } from '../../shared/ui/language-selector/language-selector.component';
import { AuthStateService } from '../auth/auth-state.service';
import { OtTranslatePipe } from '../i18n';

@Component({
  selector: 'ot-navbar',
  standalone: true,
  imports: [
    RouterLink,
    RouterLinkActive,
    OtTranslatePipe,
    OtContributionBadgeComponent,
    OtComingSoonComponent,
    OtLanguageSelectorComponent,
  ],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <header class="ot-navbar">
      <div class="ot-navbar__inner">
        <a
          class="ot-navbar__brand"
          [routerLink]="isAuthenticated() ? '/track-map' : '/login'"
        >
          {{ 'shared.app.name' | otTranslate }}
        </a>

        <nav
          class="ot-navbar__nav"
          [attr.aria-label]="'shared.nav.mainNavigation' | otTranslate"
        >
          @if (user(); as currentUser) {
            <div class="ot-navbar__user-group">
              <a
                class="ot-navbar__greeting-link"
                routerLink="/my-tracks"
                routerLinkActive="ot-navbar__link--active"
                data-testid="navbar-user-greeting"
              >
                {{
                  'shared.nav.greeting'
                    | otTranslate: {
                        firstName: currentUser.first_name,
                        lastName: currentUser.last_name,
                      }
                }}
              </a>

              @if (contributionLevel(); as level) {
                <ot-contribution-badge
                  [contributionLevel]="level"
                  [showProgress]="true"
                  [compact]="true"
                />
              }
            </div>

            <div class="ot-navbar__links">
              <a
                class="ot-navbar__link"
                routerLink="/my-tracks"
                routerLinkActive="ot-navbar__link--active"
                data-testid="navbar-my-tracks"
              >
                {{ 'shared.nav.myTracks' | otTranslate }}
              </a>

              <ot-coming-soon
                featureKey="my_routes"
                variant="nav-item"
                data-testid="navbar-my-routes"
              />

              @if (isAdmin()) {
                <a
                  class="ot-navbar__link ot-navbar__link--admin"
                  routerLink="/admin"
                  routerLinkActive="ot-navbar__link--active"
                  data-testid="navbar-admin-link"
                >
                  {{ 'shared.nav.admin' | otTranslate }}
                </a>
              }
            </div>

            <div class="ot-navbar__actions">
              <ot-language-selector />
              <button
                type="button"
                class="ot-navbar__logout-btn"
                data-testid="navbar-logout-btn"
                (click)="onLogout()"
              >
                {{ 'shared.nav.logout' | otTranslate }}
              </button>
            </div>
          } @else {
            <div class="ot-navbar__guest-actions">
              <a
                class="ot-navbar__link"
                routerLink="/privacy-and-terms-of-use"
                routerLinkActive="ot-navbar__link--active"
              >
                {{ 'shared.nav.legal' | otTranslate }}
              </a>
              <ot-language-selector />
            </div>
          }
        </nav>
      </div>
    </header>
  `,
  styles: [
    `
      .ot-navbar {
        inline-size: 100%;
        background-color: var(--ot-color-surface, #ffffff);
        border-block-end: 1px solid var(--ot-color-border, #cbd5e1);
      }

      .ot-navbar__inner {
        max-inline-size: 80rem;
        margin-inline: auto;
        padding-block: 0.625rem;
        padding-inline: 1rem;
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: space-between;
        gap: 0.75rem;
      }

      .ot-navbar__brand {
        font-size: 1.25rem;
        font-weight: 700;
        color: var(--ot-color-primary, #1b5e20);
        text-decoration: none;
      }

      .ot-navbar__nav {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 0.75rem;
        flex: 1 1 auto;
        justify-content: flex-end;
      }

      .ot-navbar__user-group,
      .ot-navbar__links,
      .ot-navbar__actions,
      .ot-navbar__guest-actions {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 0.5rem;
      }

      .ot-navbar__greeting-link,
      .ot-navbar__link {
        display: inline-flex;
        align-items: center;
        min-block-size: 2.5rem;
        padding-block: 0.25rem;
        padding-inline: 0.625rem;
        border-radius: var(--ot-radius-sm, 0.375rem);
        color: var(--ot-color-text, #0f172a);
        text-decoration: none;
        font-size: 0.9375rem;
        font-weight: 500;
      }

      .ot-navbar__greeting-link:hover,
      .ot-navbar__link:hover {
        background-color: var(--ot-color-surface-subtle, #f1f5f9);
      }

      .ot-navbar__link--active {
        color: var(--ot-color-primary, #1b5e20);
        font-weight: 600;
      }

      .ot-navbar__logout-btn {
        min-block-size: 2.5rem;
        padding-block: 0.375rem;
        padding-inline: 0.875rem;
        border: 1px solid var(--ot-color-border, #cbd5e1);
        border-radius: var(--ot-radius-sm, 0.375rem);
        background-color: var(--ot-color-surface, #ffffff);
        color: var(--ot-color-danger, #b91c1c);
        font-size: 0.875rem;
        font-weight: 600;
        cursor: pointer;
      }

      .ot-navbar__logout-btn:hover {
        background-color: #fef2f2;
      }
    `,
  ],
})
export class OtNavbarComponent {
  private readonly authState = inject(AuthStateService);

  readonly user = this.authState.user;
  readonly isAuthenticated = this.authState.isAuthenticated;
  readonly isAdmin = this.authState.isAdmin;
  readonly contributionLevel = this.authState.contributionLevel;

  onLogout(): void {
    this.authState.logout().subscribe();
  }
}
