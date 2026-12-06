import { ChangeDetectionStrategy, Component, OnInit, inject, input } from '@angular/core';
import { RouterOutlet } from '@angular/router';
import { OtHealthBannerComponent } from '../../shared/ui/health-banner/health-banner.component';
import { OtLoadingOverlayComponent } from '../../shared/ui/loading-overlay/loading-overlay.component';
import { AuthStateService } from '../auth/auth-state.service';
import { HealthMonitorService } from '../health';
import { OtDirDirective, OtTranslatePipe } from '../i18n';
import { OtNavbarComponent } from './navbar.component';

@Component({
  selector: 'ot-app-shell',
  standalone: true,
  imports: [
    RouterOutlet,
    OtDirDirective,
    OtTranslatePipe,
    OtHealthBannerComponent,
    OtLoadingOverlayComponent,
    OtNavbarComponent,
  ],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <div class="ot-app-shell" otDir>
      <a class="ot-app-shell__skip" href="#ot-main-content">
        {{ 'shared.app.skipToContent' | otTranslate }}
      </a>

      <ot-health-banner />
      <ot-navbar />

      @if (localLogoutNotice()) {
        <div
          class="ot-app-shell__notice"
          role="status"
          aria-live="polite"
          data-testid="local-logout-notice"
        >
          <span>{{ 'shared.auth.localLogoutNotice' | otTranslate }}</span>
          <button
            type="button"
            class="ot-app-shell__notice-dismiss"
            [attr.aria-label]="'shared.dialog.close' | otTranslate"
            (click)="dismissLocalLogoutNotice()"
          >
            &times;
          </button>
        </div>
      }

      <main id="ot-main-content" class="ot-app-shell__main">
        @if (useRouterOutlet()) {
          <router-outlet />
        } @else {
          <ng-content />
        }
      </main>

      <ot-loading-overlay />
    </div>
  `,
  styles: [
    `
      .ot-app-shell {
        min-block-size: 100dvh;
        display: flex;
        flex-direction: column;
        background-color: var(--ot-color-bg, #f8fafc);
        color: var(--ot-color-text, #0f172a);
        overflow-x: clip;
      }

      .ot-app-shell__skip {
        position: absolute;
        inset-inline-start: -9999px;
      }

      .ot-app-shell__skip:focus {
        position: static;
        padding: 0.5rem 1rem;
        background-color: var(--ot-color-primary, #1b5e20);
        color: #ffffff;
      }

      .ot-app-shell__notice {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 0.75rem;
        padding-block: 0.625rem;
        padding-inline: 1rem;
        background-color: var(--ot-color-warning-bg, #fef3c7);
        color: var(--ot-color-warning, #92400e);
        border-block-end: 1px solid #fcd34d;
        font-size: 0.875rem;
        text-align: start;
      }

      .ot-app-shell__notice-dismiss {
        min-inline-size: 2rem;
        min-block-size: 2rem;
        border: 0;
        background: transparent;
        color: inherit;
        font-size: 1.25rem;
        cursor: pointer;
      }

      .ot-app-shell__main {
        flex: 1 1 auto;
        inline-size: 100%;
      }
    `,
  ],
})
export class OtAppShellComponent implements OnInit {
  private readonly authState = inject(AuthStateService);
  private readonly healthMonitor = inject(HealthMonitorService);

  readonly useRouterOutlet = input<boolean, boolean | undefined>(false, {
    transform: (value) => value ?? false,
  });
  readonly autoStartHealthMonitor = input<boolean, boolean | undefined>(true, {
    transform: (value) => value ?? true,
  });

  readonly localLogoutNotice = this.authState.localLogoutNotice;

  ngOnInit(): void {
    if (this.autoStartHealthMonitor()) {
      this.healthMonitor.start();
    }
  }

  dismissLocalLogoutNotice(): void {
    this.authState.dismissLocalLogoutNotice();
  }
}
