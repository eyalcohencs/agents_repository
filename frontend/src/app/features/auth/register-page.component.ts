import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  computed,
  inject,
  input,
  signal,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormControl, FormGroup, ReactiveFormsModule } from '@angular/forms';
import { Router, RouterLink } from '@angular/router';
import { OnTrackApiClient, type RegisterRequest } from '../../api-client';
import { ApiErrorService } from '../../core/http';
import { I18nService, OtDirDirective, OtTranslatePipe, type TranslationParams } from '../../core/i18n';
import { OtFormFieldComponent, OtLanguageSelectorComponent } from '../../shared/ui';
import { registerAuthI18nScope } from './auth-i18n';
import {
  evaluateRegisterChecklist,
  otEmailValidator,
  otNameValidator,
  otPasswordValidator,
  otUsernameValidator,
  type RegisterChecklistRuleId,
  type RegisterFormValues,
} from './auth-validators';

interface LocalizedErrorMessage {
  readonly key: string;
  readonly params?: TranslationParams;
}

@Component({
  selector: 'ot-register-page',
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
            <h1 class="ot-auth-card__title">{{ 'auth.register.title' | otTranslate }}</h1>
            <p class="ot-auth-card__subtitle">{{ 'auth.register.subtitle' | otTranslate }}</p>
          </div>
          @if (showLanguageSelector()) {
            <ot-language-selector data-testid="register-language-selector" />
          }
        </header>

        @if (serverError(); as err) {
          <div
            class="ot-auth-alert ot-auth-alert--error"
            role="alert"
            aria-live="assertive"
            data-testid="register-server-error"
          >
            {{ err.key | otTranslate: err.params }}
          </div>
        }

        <form
          class="ot-auth-form"
          [formGroup]="form"
          (ngSubmit)="onSubmit()"
          novalidate
          data-testid="register-form"
        >
          <div class="ot-auth-grid">
            <ot-form-field
              fieldId="register-first-name"
              labelKey="auth.register.firstNameLabel"
              [required]="true"
              [errorKey]="fieldErrorKey('first_name')"
            >
              <input
                id="register-first-name"
                type="text"
                class="ot-input"
                formControlName="first_name"
                autocomplete="given-name"
                [attr.placeholder]="'auth.register.firstNamePlaceholder' | otTranslate"
                [attr.aria-invalid]="isFieldInvalid('first_name')"
                data-testid="register-first-name"
              />
            </ot-form-field>

            <ot-form-field
              fieldId="register-last-name"
              labelKey="auth.register.lastNameLabel"
              [required]="true"
              [errorKey]="fieldErrorKey('last_name')"
            >
              <input
                id="register-last-name"
                type="text"
                class="ot-input"
                formControlName="last_name"
                autocomplete="family-name"
                [attr.placeholder]="'auth.register.lastNamePlaceholder' | otTranslate"
                [attr.aria-invalid]="isFieldInvalid('last_name')"
                data-testid="register-last-name"
              />
            </ot-form-field>
          </div>

          <ot-form-field
            fieldId="register-email"
            labelKey="auth.register.emailLabel"
            [required]="true"
            [errorKey]="fieldErrorKey('email')"
          >
            <input
              id="register-email"
              type="email"
              class="ot-input"
              formControlName="email"
              autocomplete="email"
              [attr.placeholder]="'auth.register.emailPlaceholder' | otTranslate"
              [attr.aria-invalid]="isFieldInvalid('email')"
              data-testid="register-email"
            />
          </ot-form-field>

          <ot-form-field
            fieldId="register-username"
            labelKey="auth.register.usernameLabel"
            [required]="true"
            [errorKey]="fieldErrorKey('username')"
          >
            <input
              id="register-username"
              type="text"
              class="ot-input"
              formControlName="username"
              autocomplete="username"
              [attr.placeholder]="'auth.register.usernamePlaceholder' | otTranslate"
              [attr.aria-invalid]="isFieldInvalid('username')"
              data-testid="register-username"
            />
          </ot-form-field>

          <ot-form-field
            fieldId="register-password"
            labelKey="auth.register.passwordLabel"
            [required]="true"
            [errorKey]="fieldErrorKey('password')"
          >
            <div class="ot-password-row">
              <input
                id="register-password"
                [type]="showPassword() ? 'text' : 'password'"
                class="ot-input ot-password-row__input"
                formControlName="password"
                autocomplete="new-password"
                [attr.placeholder]="'auth.register.passwordPlaceholder' | otTranslate"
                [attr.aria-invalid]="isFieldInvalid('password')"
                data-testid="register-password"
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
                data-testid="register-password-toggle"
              >
                {{
                  (showPassword() ? 'auth.login.hidePassword' : 'auth.login.showPassword')
                    | otTranslate
                }}
              </button>
            </div>
          </ot-form-field>

          <div
            class="ot-checklist"
            role="region"
            [attr.aria-label]="'auth.register.checklistTitle' | otTranslate"
            data-testid="register-checklist"
          >
            <p class="ot-checklist__title">{{ 'auth.register.checklistTitle' | otTranslate }}</p>
            <ul class="ot-checklist__list">
              @for (item of checklist(); track item.id) {
                <li
                  class="ot-checklist__item"
                  [class.ot-checklist__item--valid]="item.valid"
                  [attr.data-rule]="item.id"
                  [attr.data-valid]="item.valid"
                >
                  <span class="ot-checklist__icon" aria-hidden="true">
                    {{ item.valid ? '✓' : '○' }}
                  </span>
                  <span class="ot-checklist__text">{{ item.labelKey | otTranslate }}</span>
                  <span class="ot-sr-only">
                    {{
                      (item.valid
                        ? 'auth.register.checklistStatusPass'
                        : 'auth.register.checklistStatusFail') | otTranslate
                    }}
                  </span>
                </li>
              }
            </ul>
          </div>

          <p class="ot-terms-notice" data-testid="register-terms-notice">
            {{ 'auth.register.termsNotice' | otTranslate }}
            <a
              class="ot-link"
              routerLink="/privacy-and-terms-of-use"
              data-testid="register-legal-link"
            >
              {{ 'auth.register.termsLink' | otTranslate }}
            </a>
          </p>

          <button
            type="submit"
            class="ot-submit-btn"
            [disabled]="!allRulesValid() || submitting()"
            data-testid="register-submit-btn"
          >
            {{
              (submitting() ? 'auth.register.submitting' : 'auth.register.submit') | otTranslate
            }}
          </button>
        </form>

        <footer class="ot-auth-card__footer">
          <span>{{ 'auth.register.haveAccount' | otTranslate }}</span>
          <a class="ot-link" routerLink="/login" data-testid="register-login-link">
            {{ 'auth.register.loginLink' | otTranslate }}
          </a>
        </footer>
      </div>
    </section>
  `,
  styles: [
    `
      .ot-auth-page { display: flex; justify-content: center; padding: 1.5rem 1rem; inline-size: 100%; box-sizing: border-box; }
      .ot-auth-card { inline-size: 100%; max-inline-size: 32rem; background: var(--ot-color-surface, #fff); border: 1px solid var(--ot-color-border, #cbd5e1); border-radius: var(--ot-radius-lg, 0.75rem); padding: 1.5rem 1.25rem; box-sizing: border-box; display: flex; flex-direction: column; gap: 1rem; }
      .ot-auth-card__header { display: flex; align-items: flex-start; justify-content: space-between; flex-wrap: wrap; gap: 0.75rem; }
      .ot-auth-card__heading { flex: 1 1 12rem; text-align: start; }
      .ot-auth-card__title { margin: 0; font-size: 1.375rem; color: var(--ot-color-text, #0f172a); }
      .ot-auth-card__subtitle, .ot-terms-notice { margin-block: 0.25rem 0.75rem; font-size: 0.875rem; color: var(--ot-color-text-muted, #475569); text-align: start; }
      .ot-auth-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(11rem, 1fr)); gap: 0.75rem; }
      .ot-input, .ot-password-toggle, .ot-submit-btn { min-block-size: var(--ot-touch-target-min, 2.75rem); border-radius: var(--ot-radius-sm, 0.375rem); box-sizing: border-box; }
      .ot-input { inline-size: 100%; padding: 0.5rem 0.75rem; border: 1px solid var(--ot-color-border, #cbd5e1); font-size: 0.9375rem; color: var(--ot-color-text, #0f172a); background: var(--ot-color-surface, #fff); }
      .ot-input:focus-visible { outline: 2px solid var(--ot-color-primary, #1b5e20); outline-offset: 1px; }
      .ot-password-row { display: flex; gap: 0.5rem; }
      .ot-password-row__input { flex: 1 1 auto; min-inline-size: 0; }
      .ot-password-toggle { flex: 0 0 auto; padding-inline: 0.75rem; border: 1px solid var(--ot-color-border, #cbd5e1); background: var(--ot-color-surface-subtle, #f1f5f9); color: var(--ot-color-text, #0f172a); font-size: 0.8125rem; cursor: pointer; }
      .ot-checklist { padding: 0.75rem 0.875rem; border-radius: var(--ot-radius-md, 0.5rem); background: var(--ot-color-surface-subtle, #f1f5f9); border: 1px solid var(--ot-color-border, #cbd5e1); margin-block-end: 0.75rem; text-align: start; }
      .ot-checklist__title { margin-block: 0 0.5rem; font-size: 0.8125rem; font-weight: 600; color: var(--ot-color-text, #0f172a); }
      .ot-checklist__list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 0.375rem; }
      .ot-checklist__item { display: flex; gap: 0.5rem; font-size: 0.8125rem; color: var(--ot-color-text-muted, #475569); }
      .ot-checklist__item--valid { color: var(--ot-color-primary, #1b5e20); font-weight: 500; }
      .ot-checklist__icon { flex: 0 0 auto; font-weight: 700; }
      .ot-auth-alert { padding: 0.625rem 0.875rem; border-radius: var(--ot-radius-sm, 0.375rem); font-size: 0.875rem; text-align: start; }
      .ot-auth-alert--error { background: #fef2f2; color: var(--ot-color-danger, #b91c1c); border: 1px solid #fecaca; }
      .ot-submit-btn { inline-size: 100%; padding: 0.625rem 1rem; border: 1px solid var(--ot-color-primary, #1b5e20); background: var(--ot-color-primary, #1b5e20); color: #fff; font-size: 1rem; font-weight: 600; cursor: pointer; }
      .ot-submit-btn:disabled { opacity: 0.55; cursor: not-allowed; }
      .ot-auth-card__footer { display: flex; flex-wrap: wrap; justify-content: center; gap: 0.375rem; font-size: 0.875rem; color: var(--ot-color-text-muted, #475569); padding-block-start: 0.5rem; border-block-start: 1px solid var(--ot-color-border, #cbd5e1); }
      .ot-link { color: var(--ot-color-primary, #1b5e20); font-weight: 600; text-decoration: underline; }
      .ot-sr-only { position: absolute; inline-size: 1px; block-size: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
    `,
  ],
})
export class RegisterPageComponent {
  private readonly api = inject(OnTrackApiClient);
  private readonly apiError = inject(ApiErrorService);
  private readonly i18n = inject(I18nService);
  private readonly router = inject(Router);
  private readonly destroyRef = inject(DestroyRef);

  readonly showLanguageSelector = input<boolean, boolean | undefined>(true, {
    transform: (value) => value ?? true,
  });

  readonly form = new FormGroup({
    first_name: new FormControl<string>('', {
      nonNullable: true,
      validators: [otNameValidator],
    }),
    last_name: new FormControl<string>('', {
      nonNullable: true,
      validators: [otNameValidator],
    }),
    email: new FormControl<string>('', {
      nonNullable: true,
      validators: [otEmailValidator],
    }),
    username: new FormControl<string>('', {
      nonNullable: true,
      validators: [otUsernameValidator],
    }),
    password: new FormControl<string>('', {
      nonNullable: true,
      validators: [otPasswordValidator],
    }),
  });

  private readonly formValuesSignal = signal<RegisterFormValues>(this.form.getRawValue());
  private readonly fieldServerErrorSignal = signal<Partial<Record<RegisterChecklistRuleId, string>>>(
    {},
  );

  readonly checklist = computed(() => evaluateRegisterChecklist(this.formValuesSignal()));
  readonly allRulesValid = computed(() => this.checklist().every((item) => item.valid));
  readonly submitting = signal<boolean>(false);
  readonly showPassword = signal<boolean>(false);
  readonly serverError = signal<LocalizedErrorMessage | null>(null);

  constructor() {
    registerAuthI18nScope(this.i18n);

    this.form.valueChanges.pipe(takeUntilDestroyed(this.destroyRef)).subscribe(() => {
      this.formValuesSignal.set(this.form.getRawValue());
      if (this.serverError() !== null) {
        this.serverError.set(null);
      }
      if (Object.keys(this.fieldServerErrorSignal()).length > 0) {
        this.fieldServerErrorSignal.set({});
      }
    });
  }

  togglePasswordVisibility(): void {
    this.showPassword.update((visible) => !visible);
  }

  isFieldInvalid(field: RegisterChecklistRuleId): boolean {
    if (this.fieldServerErrorSignal()[field]) {
      return true;
    }
    const control = this.form.controls[field];
    return control.invalid && (control.touched || control.dirty);
  }

  fieldErrorKey(field: RegisterChecklistRuleId): string | undefined {
    const serverKey = this.fieldServerErrorSignal()[field];
    if (serverKey) {
      return serverKey;
    }

    const control = this.form.controls[field];
    if (!control.invalid || (!control.touched && !control.dirty)) {
      return undefined;
    }

    switch (field) {
      case 'first_name':
        return 'auth.register.errors.firstNameInvalid';
      case 'last_name':
        return 'auth.register.errors.lastNameInvalid';
      case 'email':
        return 'auth.register.errors.emailInvalid';
      case 'username':
        return 'auth.register.errors.usernameInvalid';
      case 'password':
        return 'auth.register.errors.passwordInvalid';
    }
  }

  onSubmit(): void {
    this.form.markAllAsTouched();
    this.formValuesSignal.set(this.form.getRawValue());

    if (!this.allRulesValid() || this.submitting()) {
      return;
    }

    const raw = this.form.getRawValue();
    const payload: RegisterRequest = {
      first_name: raw.first_name.trim(),
      last_name: raw.last_name.trim(),
      email: raw.email.trim(),
      username: raw.username,
      password: raw.password,
      preferred_language: this.i18n.language(),
    };

    this.submitting.set(true);
    this.serverError.set(null);
    this.fieldServerErrorSignal.set({});

    // AC-49: Registration MUST NOT invoke LoadingOverlayService.
    this.api.authRegister(payload).subscribe({
      next: (response) => {
        this.submitting.set(false);
        if (response.status === 'succeed' || response.user_id > 0) {
          void this.router.navigate(['/login']);
        }
      },
      error: (error: unknown) => {
        this.submitting.set(false);
        this.applyServerError(error);
      },
    });
  }

  private applyServerError(error: unknown): void {
    const normalized = this.apiError.getNormalizedError(error);

    if (normalized.code === 'USERNAME_TAKEN') {
      this.fieldServerErrorSignal.set({ username: 'auth.register.errors.usernameTaken' });
      this.serverError.set({ key: 'auth.register.errors.usernameTaken' });
      return;
    }

    if (normalized.code === 'EMAIL_TAKEN') {
      this.fieldServerErrorSignal.set({ email: 'auth.register.errors.emailTaken' });
      this.serverError.set({ key: 'auth.register.errors.emailTaken' });
      return;
    }

    if (normalized.code === 'RATE_LIMITED' || normalized.status === 429) {
      const retrySeconds = normalized.retryAfterSeconds;
      if (retrySeconds !== null && retrySeconds > 0) {
        this.serverError.set({
          key: 'shared.errors.RATE_LIMITED_RETRY',
          params: { seconds: retrySeconds },
        });
      } else {
        this.serverError.set({ key: 'shared.errors.RATE_LIMITED' });
      }
      return;
    }

    if (
      normalized.code === 'VALIDATION_ERROR' ||
      normalized.status === 400 ||
      normalized.status === 422
    ) {
      this.serverError.set({ key: 'auth.register.errors.validationFailed' });
      return;
    }

    if (normalized.status === 0 || normalized.status === 503) {
      this.serverError.set({ key: 'shared.errors.SERVICE_UNAVAILABLE' });
      return;
    }

    this.serverError.set({ key: 'auth.register.errors.generalFailure' });
  }
}
