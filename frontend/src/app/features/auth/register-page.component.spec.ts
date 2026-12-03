import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { Router, provideRouter } from '@angular/router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { I18nService } from '../../core/i18n';
import { LoadingOverlayService } from '../../core/loading';
import { MOCK_REGISTER_RESPONSE } from '../../shared/contracts';
import { RegisterPageComponent } from './register-page.component';

function setInputValue(el: HTMLInputElement, value: string): void {
  el.value = value;
  el.dispatchEvent(new Event('input'));
  el.dispatchEvent(new Event('blur'));
}

describe('RegisterPageComponent (AC-1..AC-4, AC-6, AC-49, AC-109..AC-111)', () => {
  let httpMock: HttpTestingController;
  let router: Router;
  let i18n: I18nService;
  let loadingOverlay: LoadingOverlayService;

  beforeEach(() => {
    localStorage.clear();
    document.documentElement.removeAttribute('lang');
    document.documentElement.removeAttribute('dir');

    TestBed.configureTestingModule({
      imports: [RegisterPageComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });

    httpMock = TestBed.inject(HttpTestingController);
    router = TestBed.inject(Router);
    i18n = TestBed.inject(I18nService);
    loadingOverlay = TestBed.inject(LoadingOverlayService);
  });

  afterEach(() => {
    httpMock.verify();
    localStorage.clear();
  });

  it('AC-1 & AC-2: updates live 5-item checklist on input and keeps Sign up disabled until all 5 rules pass', () => {
    const fixture = TestBed.createComponent(RegisterPageComponent);
    fixture.detectChanges();

    const root = fixture.nativeElement as HTMLElement;
    const firstName = root.querySelector('[data-testid="register-first-name"]') as HTMLInputElement;
    const lastName = root.querySelector('[data-testid="register-last-name"]') as HTMLInputElement;
    const email = root.querySelector('[data-testid="register-email"]') as HTMLInputElement;
    const username = root.querySelector('[data-testid="register-username"]') as HTMLInputElement;
    const password = root.querySelector('[data-testid="register-password"]') as HTMLInputElement;
    const submitBtn = root.querySelector('[data-testid="register-submit-btn"]') as HTMLButtonElement;

    const ruleState = (rule: string): string | null =>
      root.querySelector(`[data-rule="${rule}"]`)?.getAttribute('data-valid') ?? null;

    expect(submitBtn.disabled).toBe(true);
    expect(ruleState('first_name')).toBe('false');
    expect(ruleState('last_name')).toBe('false');
    expect(ruleState('email')).toBe('false');
    expect(ruleState('username')).toBe('false');
    expect(ruleState('password')).toBe('false');

    // Violating inputs (AC-2)
    setInputValue(firstName, '12345678901234567'); // 17 chars
    setInputValue(lastName, '   '); // whitespace-only
    setInputValue(email, 'not-an-email');
    setInputValue(username, 'user123'); // digits disallowed
    setInputValue(password, 'Aa1#'); // disallowed special char '#'
    fixture.detectChanges();

    expect(ruleState('first_name')).toBe('false');
    expect(ruleState('last_name')).toBe('false');
    expect(ruleState('email')).toBe('false');
    expect(ruleState('username')).toBe('false');
    expect(ruleState('password')).toBe('false');
    expect(submitBtn.disabled).toBe(true);

    // Satisfy 4 of 5 -> still disabled
    setInputValue(firstName, 'Eyal');
    setInputValue(lastName, 'Cohen');
    setInputValue(email, 'eyal@example.com');
    setInputValue(username, 'EyalRider');
    setInputValue(password, 'Aa1'); // 3 chars -> still invalid
    fixture.detectChanges();

    expect(ruleState('first_name')).toBe('true');
    expect(ruleState('last_name')).toBe('true');
    expect(ruleState('email')).toBe('true');
    expect(ruleState('username')).toBe('true');
    expect(ruleState('password')).toBe('false');
    expect(submitBtn.disabled).toBe(true);

    // Satisfy 5th rule -> enables submit
    setInputValue(password, 'Pass1!');
    fixture.detectChanges();

    expect(ruleState('password')).toBe('true');
    expect(submitBtn.disabled).toBe(false);
  });

  it('AC-3, AC-49 & AC-111: submits preferred_language, redirects to /login on succeed, and never triggers LoadingOverlayService', () => {
    const navSpy = vi.spyOn(router, 'navigate').mockResolvedValue(true);
    const overlayShowSpy = vi.spyOn(loadingOverlay, 'show');
    const overlayTrackSpy = vi.spyOn(loadingOverlay, 'track');

    i18n.setLanguage('en', { syncServer: false, broadcast: false });

    const fixture = TestBed.createComponent(RegisterPageComponent);
    fixture.detectChanges();

    const root = fixture.nativeElement as HTMLElement;
    setInputValue(root.querySelector('[data-testid="register-first-name"]') as HTMLInputElement, 'Eyal');
    setInputValue(root.querySelector('[data-testid="register-last-name"]') as HTMLInputElement, 'Cohen');
    setInputValue(
      root.querySelector('[data-testid="register-email"]') as HTMLInputElement,
      'eyal@example.com',
    );
    setInputValue(
      root.querySelector('[data-testid="register-username"]') as HTMLInputElement,
      'EyalRider',
    );
    setInputValue(root.querySelector('[data-testid="register-password"]') as HTMLInputElement, 'Pass1!');
    fixture.detectChanges();

    const form = root.querySelector('[data-testid="register-form"]') as HTMLFormElement;
    form.dispatchEvent(new Event('submit'));
    fixture.detectChanges();

    // AC-49: global spinner MUST NOT activate during registration
    expect(loadingOverlay.active()).toBe(false);
    expect(overlayShowSpy).not.toHaveBeenCalled();
    expect(overlayTrackSpy).not.toHaveBeenCalled();

    const req = httpMock.expectOne('/api/auth/register');
    expect(req.request.method).toBe('POST');
    expect(req.request.body).toEqual({
      first_name: 'Eyal',
      last_name: 'Cohen',
      email: 'eyal@example.com',
      username: 'EyalRider',
      password: 'Pass1!',
      preferred_language: 'en',
    });

    req.flush({ ...MOCK_REGISTER_RESPONSE, preferred_language: 'en' });
    fixture.detectChanges();

    expect(navSpy).toHaveBeenCalledWith(['/login']);
    expect(loadingOverlay.active()).toBe(false);
  });

  it('AC-4: maps USERNAME_TAKEN, EMAIL_TAKEN, VALIDATION_ERROR, RATE_LIMITED, and 500 distinctly', () => {
    i18n.setLanguage('en', { syncServer: false, broadcast: false });

    const fixture = TestBed.createComponent(RegisterPageComponent);
    fixture.detectChanges();

    const root = fixture.nativeElement as HTMLElement;
    const fillValid = () => {
      setInputValue(root.querySelector('[data-testid="register-first-name"]') as HTMLInputElement, 'Alice');
      setInputValue(root.querySelector('[data-testid="register-last-name"]') as HTMLInputElement, 'Rider');
      setInputValue(
        root.querySelector('[data-testid="register-email"]') as HTMLInputElement,
        'alice@example.com',
      );
      setInputValue(
        root.querySelector('[data-testid="register-username"]') as HTMLInputElement,
        'AliceRider',
      );
      setInputValue(root.querySelector('[data-testid="register-password"]') as HTMLInputElement, 'Pass1!');
      fixture.detectChanges();
    };

    const submitForm = () => {
      (root.querySelector('[data-testid="register-form"]') as HTMLFormElement).dispatchEvent(
        new Event('submit'),
      );
      fixture.detectChanges();
    };

    fillValid();

    // 1. USERNAME_TAKEN
    submitForm();
    httpMock
      .expectOne('/api/auth/register')
      .flush({ code: 'USERNAME_TAKEN', message: 'duplicate username' }, { status: 409, statusText: 'Conflict' });
    fixture.detectChanges();
    const usernameTakenText = root
      .querySelector('[data-testid="register-server-error"]')
      ?.textContent?.trim();
    expect(usernameTakenText).toContain('username is already taken');

    // 2. EMAIL_TAKEN
    submitForm();
    httpMock
      .expectOne('/api/auth/register')
      .flush({ code: 'EMAIL_TAKEN', message: 'duplicate email' }, { status: 409, statusText: 'Conflict' });
    fixture.detectChanges();
    const emailTakenText = root
      .querySelector('[data-testid="register-server-error"]')
      ?.textContent?.trim();
    expect(emailTakenText).toContain('email address is already registered');
    expect(emailTakenText).not.toBe(usernameTakenText);

    // 3. VALIDATION_ERROR
    submitForm();
    httpMock
      .expectOne('/api/auth/register')
      .flush({ code: 'VALIDATION_ERROR', message: 'bad payload' }, { status: 422, statusText: 'Unprocessable' });
    fixture.detectChanges();
    const validationText = root
      .querySelector('[data-testid="register-server-error"]')
      ?.textContent?.trim();
    expect(validationText).toContain('registration fields are invalid');

    // 4. RATE_LIMITED with Retry-After
    submitForm();
    httpMock.expectOne('/api/auth/register').flush(
      { code: 'RATE_LIMITED', message: 'slow down', details: { retry_after_seconds: 30 } },
      { status: 429, statusText: 'Too Many Requests', headers: { 'Retry-After': '30' } },
    );
    fixture.detectChanges();
    const rateLimitedText = root
      .querySelector('[data-testid="register-server-error"]')
      ?.textContent?.trim();
    expect(rateLimitedText).toContain('30');

    // 5. General 500 failure
    submitForm();
    httpMock
      .expectOne('/api/auth/register')
      .flush({ code: 'INTERNAL_ERROR', message: 'boom' }, { status: 500, statusText: 'Server Error' });
    fixture.detectChanges();
    const generalText = root
      .querySelector('[data-testid="register-server-error"]')
      ?.textContent?.trim();
    expect(generalText).toContain('could not be completed');
  });

  it('AC-6, AC-109 & AC-110: renders /login and /privacy-and-terms-of-use links, defaults to Hebrew RTL, and switches to English LTR preserving typed form inputs', () => {
    const fixture = TestBed.createComponent(RegisterPageComponent);
    fixture.detectChanges();

    const root = fixture.nativeElement as HTMLElement;
    const section = root.querySelector('section') as HTMLElement;
    expect(section.getAttribute('dir')).toBe('rtl');

    const loginLink = root.querySelector('[data-testid="register-login-link"]') as HTMLAnchorElement;
    const legalLink = root.querySelector('[data-testid="register-legal-link"]') as HTMLAnchorElement;
    expect(loginLink.getAttribute('href')).toBe('/login');
    expect(legalLink.getAttribute('href')).toBe('/privacy-and-terms-of-use');
    expect(root.querySelector('[data-testid="register-terms-notice"]')).not.toBeNull();
    expect(root.querySelector('[data-testid="register-language-selector"]')).not.toBeNull();

    // Type partial inputs in Hebrew mode
    const firstName = root.querySelector('[data-testid="register-first-name"]') as HTMLInputElement;
    setInputValue(firstName, 'Eyal');
    fixture.detectChanges();

    // Switch to English LTR at runtime
    i18n.setLanguage('en');
    fixture.detectChanges();

    expect(section.getAttribute('dir')).toBe('ltr');
    expect(firstName.value).toBe('Eyal');
    expect(root.querySelector('[data-testid="register-submit-btn"]')?.textContent?.trim()).toBe(
      'Sign up',
    );
  });
});
