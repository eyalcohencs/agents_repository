import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  type OnInit,
  computed,
  inject,
  input,
  signal,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormControl, FormGroup, ReactiveFormsModule } from '@angular/forms';
import { Router, RouterLink } from '@angular/router';
import { AuthStateService } from '../../core/auth';
import { HealthMonitorService } from '../../core/health';
import { ApiErrorService } from '../../core/http';
import { I18nService, OtDirDirective, OtTranslatePipe, type TranslationParams } from '../../core/i18n';
import { OtFormFieldComponent, OtLanguageSelectorComponent } from '../../shared/ui';
import { registerAuthI18nScope } from './auth-i18n';

interface LocalizedErrorMessage {
  readonly key: string;
  readonly params?: TranslationParams;
}

interface LoginFormValues {
  readonly username: string;
  readonly password: string;
}

@Component({
  selector: 'ot-login-page',
  standalone: true,
  imports: [
    ReactiveFormsModule,
    RouterLink,
    OtDirDirective,
    OtTranslatePipe,
    OtFormFieldComponent,
    OtLanguageSelectorComponent,
  ],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <section class="ot-auth-page" otDir>
      <div class="ot-auth-card">
        <header class="ot-auth-card__header">
          <div class="ot-auth-card__heading">
            <h1 class="ot-auth-card__title">{{ 'auth.login.title' | otTranslate }}</h1>
            <p class="ot-auth-card__subtitle">{{ 'auth.login.subtitle' | otTranslate }}</p>
          </div>
          @if (showLanguageSelector()) {
            <ot-language-selector data-testid="login-language-selector" />
          }
        </header>

        @if (localLogoutNotice()) {
          <div
            class="ot-auth-alert ot-auth-alert--warning ot-notice-row"
            role="status"
            aria-live="polite"
            data-testid="login-local-logout-notice"
          >
            <span>{{ 'shared.auth.localLogoutNotice' | otTranslate }}</span>
            <button
              type="button"
              class="ot-notice-dismiss"
              [attr.aria-label]="'shared.dialog.close' | otTranslate"
              (click)="dismissLocalLogoutNotice()"
              data-testid="dismiss-local-logout-notice-btn"
            >
              &times;
            </button>
          </div>
        }

        @if (logoutPending(); as pending) {
          <div
            class="ot-auth-alert ot-auth-alert--warning ot-pending-logout"
            role="status"
            aria-live="polite"
            data-testid="logout-pending-banner"
          >
            <strong class="ot-pending-logout__title">
              {{ 'auth.logoutPending.title' | otTranslate }}
            </strong>
            <p class="ot-pending-logout__body">
              {{ 'auth.logoutPending.description' | otTranslate }}
            </p>
            <div class="ot-pending-logout__actions">
              <span class="ot-pending-logout__meta" data-testid="logout-pending-attempts">
                {{ 'auth.logoutPending.attempts' | otTranslate: { count: pending.attempts } }}
              </span>
              <button
                type="button"
                class="ot-retry-btn"
                [disabled]="retryingLogout()"
                (click)="onRetryPendingLogout()"
                data-testid="retry-pending-logout-btn"
              >
                {{
                  (retryingLogout()
                    ? 'auth.logoutPending.retryingButton'
                    : 'auth.logoutPending.retryButton') | otTranslate
                }}
              </button>
            </div>
          </div>
        }

        @if (retryFeedbackKey(); as feedbackKey) {
          <div
            class="ot-auth-alert ot-auth-alert--info"
            role="status"
            aria-live="polite"
            data-testid="logout-retry-feedback"
          >
            {{ feedbackKey | otTranslate }}
          </div>
        }

        @if (errorState(); as err) {
          <div
            class="ot-auth-alert ot-auth-alert--error"
            role="alert"
            aria-live="assertive"
            data-testid="login-error-banner"
          >
            <p class="ot-auth-alert__message">{{ err.key | otTranslate: err.params }}</p>
            @if (showForgotPasswordSupport()) {
              <a
                class="ot-support-link"
                [attr.href]="supportMailtoHref()"
                data-testid="login-forgot-password-support"
              >
                {{ 'auth.login.forgotPasswordContactSupport' | otTranslate }}
              </a>
            }
          </div>
        }

        <form
          class="ot-auth-form"
          [formGroup]="form"
          (ngSubmit)="onSubmit()"
          novalidate
          data-testid="login-form"
        >
          <ot-form-field
            fieldId="login-username"
            labelKey="auth.login.usernameLabel"
            [required]="true"
          >
            <input
              id="login-username"
              type="text"
              class="ot-input"
              formControlName="username"
              autocomplete="username"
              [attr.placeholder]="'auth.login.usernamePlaceholder' | otTranslate"
              data-testid="login-username"
            />
          </ot-form-field>

          <ot-form-field
            fieldId="login-password"
            labelKey="auth.login.passwordLabel"
            [required]="true"
          >
            <div class="ot-password-row">
              <input
                id="login-password"
                [type]="showPassword() ? 'text' : 'password'"
                class="ot-input ot-password-row__input"
                formControlName="password"
                autocomplete="current-password"
                [attr.placeholder]="'auth.login.passwordPlaceholder' | otTranslate"
                data-testid="login-password"
              />
              <button
                type="button"
                class="ot-password-toggle"
                [attr.aria-pressed]="showPassword()"
                [attr.aria-label]="
                  (showPassword() ? 'auth.login.hidePassword' : 'auth.login.showPassword')
                    | otTranslate
                "
                (click)="togglePasswordVisibility()"
                data-testid="login-password-toggle"
              >
                {{
                  (showPassword() ? 'auth.login.hidePassword' : 'auth.login.showPassword')
                    | otTranslate
                }}
              </button>
            </div>
          </ot-form-field>

          <button
            type="submit"
            class="ot-submit-btn"
            [disabled]="!canSubmit()"
            data-testid="login-submit-btn"
          >
            {{ (submitting() ? 'auth.login.submitting' : 'auth.login.submit') | otTranslate }}
          </button>
        </form>

        <p class="ot-terms-notice">
          {{ 'auth.login.termsNotice' | otTranslate }}
          <a
            class="ot-link"
            routerLink="/privacy-and-terms-of-use"
            data-testid="login-legal-link"
          >
            {{ 'auth.login.termsLink' | otTranslate }}
          </a>
        </p>

        <footer class="ot-auth-card__footer">
          <span>{{ 'auth.login.noAccount' | otTranslate }}</span>
          <a class="ot-link" routerLink="/register" data-testid="login-register-link">
            {{ 'auth.login.registerLink' | otTranslate }}
          </a>
        </footer>
      </div>
    </section>
  `,
  styles: [
    `
      .ot-auth-page { display: flex; justify-content: center; padding: 1.5rem 1rem; inline-size: 100%; box-sizing: border-box; }
      .ot-auth-card { inline-size: 100%; max-inline-size: 28rem; background: var(--ot-color-surface, #fff); border: 1px solid var(--ot-color-border, #cbd5e1); border-radius: var(--ot-radius-lg, 0.75rem); padding: 1.5rem 1.25rem; box-sizing: border-box; display: flex; flex-direction: column; gap: 1rem; }
      .ot-auth-card__header { display: flex; align-items: flex-start; justify-content: space-between; flex-wrap: wrap; gap: 0.75rem; }
      .ot-auth-card__heading { flex: 1 1 11rem; text-align: start; }
      .ot-auth-card__title { margin: 0; font-size: 1.375rem; color: var(--ot-color-text, #0f172a); }
      .ot-auth-card__subtitle, .ot-terms-notice { margin-block: 0.25rem 0; font-size: 0.875rem; color: var(--ot-color-text-muted, #475569); text-align: start; }
      .ot-input, .ot-password-toggle, .ot-submit-btn { min-block-size: var(--ot-touch-target-min, 2.75rem); border-radius: var(--ot-radius-sm, 0.375rem); box-sizing: border-box; }
      .ot-input { inline-size: 100%; padding: 0.5rem 0.75rem; border: 1px solid var(--ot-color-border, #cbd5e1); font-size: 0.9375rem; color: var(--ot-color-text, #0f172a); background: var(--ot-color-surface, #fff); }
      .ot-input:focus-visible { outline: 2px solid var(--ot-color-primary, #1b5e20); outline-offset: 1px; }
      .ot-password-row { display: flex; gap: 0.5rem; }
      .ot-password-row__input { flex: 1 1 auto; min-inline-size: 0; }
      .ot-password-toggle { flex: 0 0 auto; padding-inline: 0.75rem; border: 1px solid var(--ot-color-border, #cbd5e1); background: var(--ot-color-surface-subtle, #f1f5f9); color: var(--ot-color-text, #0f172a); font-size: 0.8125rem; cursor: pointer; }
      .ot-auth-alert { padding: 0.625rem 0.875rem; border-radius: var(--ot-radius-sm, 0.375rem); font-size: 0.875rem; text-align: start; }
      .ot-auth-alert__message, .ot-pending-logout__body { margin: 0; }
      .ot-auth-alert--error { background: #fef2f2; color: var(--ot-color-danger, #b91c1c); border: 1px solid #fecaca; display: flex; flex-direction: column; gap: 0.375rem; }
      .ot-auth-alert--warning { background: var(--ot-color-warning-bg, #fef3c7); color: var(--ot-color-warning, #92400e); border: 1px solid #fcd34d; }
      .ot-auth-alert--info { background: #f0fdf4; color: var(--ot-color-primary, #1b5e20); border: 1px solid #bbf7d0; }
      .ot-notice-row, .ot-pending-logout__actions { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 0.5rem; }
      .ot-notice-dismiss { flex: 0 0 auto; min-inline-size: 2rem; min-block-size: 2rem; border: 0; background: transparent; color: inherit; font-size: 1.25rem; cursor: pointer; }
      .ot-pending-logout { display: flex; flex-direction: column; gap: 0.5rem; }
      .ot-pending-logout__meta { font-size: 0.75rem; font-weight: 600; }
      .ot-retry-btn { min-block-size: 2.25rem; padding: 0.375rem 0.75rem; border: 1px solid currentColor; border-radius: var(--ot-radius-sm, 0.375rem); background: var(--ot-color-surface, #fff); color: inherit; font-size: 0.8125rem; font-weight: 600; cursor: pointer; }
      .ot-retry-btn:disabled, .ot-submit-btn:disabled { opacity: 0.55; cursor: not-allowed; }
      .ot-support-link { color: var(--ot-color-danger, #b91c1c); font-weight: 600; text-decoration: underline; align-self: flex-start; }
      .ot-submit-btn { inline-size: 100%; padding: 0.625rem 1rem; border: 1px solid var(--ot-color-primary, #1b5e20); background: var(--ot-color-primary, #1b5e20); color: #fff; font-size: 1rem; font-weight: 600; cursor: pointer; }
      .ot-auth-card__footer { display: flex; flex-wrap: wrap; justify-content: center; gap: 0.375rem; font-size: 0.875rem; color: var(--ot-color-text-muted, #475569); padding-block-start: 0.5rem; border-block-start: 1px solid var(--ot-color-border, #cbd5e1); }
      .ot-link { color: var(--ot-color-primary, #1b5e20); font-weight: 600; text-decoration: underline; }
    `,
  ],
})
export class LoginPageComponent implements OnInit {
  private readonly authState = inject(AuthStateService);
  private readonly healthMonitor = inject(HealthMonitorService);
  private readonly apiError = inject(ApiErrorService);
  private readonly i18n = inject(I18nService);
  private readonly router = inject(Router);
  private readonly destroyRef = inject(DestroyRef);

  readonly showLanguageSelector = input<boolean, boolean | undefined>(true, {
    transform: (value) => value ?? true,
  });
  readonly autoStartHealthMonitor = input<boolean, boolean | undefined>(true, {
    transform: (value) => value ?? true,
  });

  readonly form = new FormGroup({
    username: new FormControl<string>('', { nonNullable: true }),
    password: new FormControl<string>('', { nonNullable: true }),
  });

  private readonly formValuesSignal = signal<LoginFormValues>(this.form.getRawValue());

  readonly logoutPending = this.authState.logoutPending;
  readonly localLogoutNotice = this.authState.localLogoutNotice;
  readonly supportMailtoHref = this.healthMonitor.supportMailtoHref;

  readonly submitting = signal<boolean>(false);
  readonly retryingLogout = signal<boolean>(false);
  readonly showPassword = signal<boolean>(false);
  readonly showForgotPasswordSupport = signal<boolean>(false);
  readonly errorState = signal<LocalizedErrorMessage | null>(null);
  readonly retryFeedbackKey = signal<string | null>(null);

  readonly canSubmit = computed(() => {
    const values = this.formValuesSignal();
    return values.username.trim().length > 0 && values.password.length > 0 && !this.submitting();
  });

  constructor() {
    registerAuthI18nScope(this.i18n);

    this.form.valueChanges.pipe(takeUntilDestroyed(this.destroyRef)).subscribe(() => {
      this.formValuesSignal.set(this.form.getRawValue());
    });
  }

  ngOnInit(): void {
    if (this.autoStartHealthMonitor()) {
      this.healthMonitor.start();
    }
  }

  togglePasswordVisibility(): void {
    this.showPassword.update((visible) => !visible);
  }

  dismissLocalLogoutNotice(): void {
    this.authState.dismissLocalLogoutNotice();
  }

  onRetryPendingLogout(): void {
    if (this.retryingLogout() || this.logoutPending() === null) {
      return;
    }

    this.retryingLogout.set(true);
    this.retryFeedbackKey.set(null);

    // AC-49: Logout retry MUST NOT invoke LoadingOverlayService.
    this.authState.retryPendingLogout().subscribe({
      next: (confirmed) => {
        this.retryingLogout.set(false);
        this.retryFeedbackKey.set(
          confirmed ? 'auth.logoutPending.retrySucceeded' : 'auth.logoutPending.retryFailed',
        );
      },
      error: () => {
        this.retryingLogout.set(false);
        this.retryFeedbackKey.set('auth.logoutPending.retryFailed');
      },
    });
  }

  onSubmit(): void {
    this.formValuesSignal.set(this.form.getRawValue());
    if (!this.canSubmit()) {
      return;
    }

    const raw = this.form.getRawValue();
    this.submitting.set(true);
    this.errorState.set(null);
    this.showForgotPasswordSupport.set(false);
    this.retryFeedbackKey.set(null);

    // AC-49: Login MUST NOT invoke LoadingOverlayService.
    this.authState
      .login({
        username: raw.username.trim(),
        password: raw.password,
      })
      .subscribe({
        next: () => {
          this.submitting.set(false);
          void this.router.navigate(['/track-map']);
        },
        error: (error: unknown) => {
          this.submitting.set(false);
          this.applyLoginError(error);
        },
      });
  }

  private applyLoginError(error: unknown): void {
    const normalized = this.apiError.getNormalizedError(error);

    // AC-8 Anti-enumeration: unknown username, wrong password, and inactive account
    // MUST display the exact same message and reveal the support mailto link.
    if (
      normalized.status === 401 ||
      normalized.code === 'INVALID_CREDENTIALS' ||
      normalized.code === 'ACCOUNT_INACTIVE' ||
      normalized.code === 'UNAUTHORIZED'
    ) {
      this.errorState.set({ key: 'auth.login.invalidCredentials' });
      this.showForgotPasswordSupport.set(true);
      return;
    }

    if (normalized.status === 429 || normalized.code === 'RATE_LIMITED') {
      const retrySeconds = normalized.retryAfterSeconds;
      if (retrySeconds !== null && retrySeconds > 0) {
        this.errorState.set({
          key: 'shared.errors.RATE_LIMITED_RETRY',
          params: { seconds: retrySeconds },
        });
      } else {
        this.errorState.set({ key: 'shared.errors.RATE_LIMITED' });
      }
      return;
    }

    const fallbackKey = this.i18n.hasKey(normalized.i18nKey)
      ? normalized.i18nKey
      : 'shared.errors.INTERNAL_ERROR';
    this.errorState.set({ key: fallbackKey });
  }
}
