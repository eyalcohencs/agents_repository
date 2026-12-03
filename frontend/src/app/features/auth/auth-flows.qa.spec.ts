import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { Router, provideRouter } from '@angular/router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AuthStateService } from '../../core/auth';
import { HealthMonitorService } from '../../core/health';
import { I18nService } from '../../core/i18n';
import { LoadingOverlayService } from '../../core/loading';
import {
  LOGOUT_PENDING_STORAGE_KEY,
  MOCK_HEALTH_RESPONSE,
  MOCK_LOGIN_RESPONSE,
  MOCK_LOGOUT_RESPONSE,
  MOCK_PUBLIC_CONFIG_RESPONSE,
  MOCK_REGISTER_RESPONSE,
} from '../../shared/contracts';
import { LoginPageComponent } from './login-page.component';
import { RegisterPageComponent } from './register-page.component';

/**
 * Independent QA flows for T-021 (AC-1..AC-4, AC-6..AC-8, AC-11, AC-49, AC-109).
 * Complements the developer specs with boundary values, negative paths and stateful edge cases.
 */
function setInputValue(el: HTMLInputElement, value: string): void {
  el.value = value;
  el.dispatchEvent(new Event('input'));
  el.dispatchEvent(new Event('blur'));
}

function q<T extends Element = HTMLElement>(root: HTMLElement, testId: string): T {
  const el = root.querySelector(`[data-testid="${testId}"]`);
  if (!el) {
    throw new Error(`missing [data-testid="${testId}"]`);
  }
  return el as unknown as T;
}

function maybe(root: HTMLElement, testId: string): HTMLElement | null {
  return root.querySelector(`[data-testid="${testId}"]`);
}

describe('QA RegisterPageComponent flows (AC-1..AC-4, AC-6, AC-49)', () => {
  let httpMock: HttpTestingController;
  let router: Router;
  let i18n: I18nService;
  let overlay: LoadingOverlayService;
  let fixture: ComponentFixture<RegisterPageComponent>;
  let root: HTMLElement;

  const valid = {
    first: 'Alice',
    last: 'Rider',
    email: 'alice@example.com',
    username: 'AliceRider',
    password: 'Pass1!',
  };

  function fill(values: Partial<typeof valid> = {}): void {
    const v = { ...valid, ...values };
    setInputValue(q<HTMLInputElement>(root, 'register-first-name'), v.first);
    setInputValue(q<HTMLInputElement>(root, 'register-last-name'), v.last);
    setInputValue(q<HTMLInputElement>(root, 'register-email'), v.email);
    setInputValue(q<HTMLInputElement>(root, 'register-username'), v.username);
    setInputValue(q<HTMLInputElement>(root, 'register-password'), v.password);
    fixture.detectChanges();
  }

  const submitDisabled = (): boolean => q<HTMLButtonElement>(root, 'register-submit-btn').disabled;
  const rule = (id: string): string | null =>
    root.querySelector(`[data-rule="${id}"]`)?.getAttribute('data-valid') ?? null;
  const submitForm = (): void => {
    q<HTMLFormElement>(root, 'register-form').dispatchEvent(new Event('submit'));
    fixture.detectChanges();
  };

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
    overlay = TestBed.inject(LoadingOverlayService);
    i18n.setLanguage('en', { syncServer: false, broadcast: false });
    fixture = TestBed.createComponent(RegisterPageComponent);
    fixture.detectChanges();
    root = fixture.nativeElement as HTMLElement;
  });

  afterEach(() => {
    httpMock.verify();
    localStorage.clear();
  });

  it('AC-1: renders exactly 5 checklist items, all red initially, Sign up disabled', () => {
    const items = root.querySelectorAll('[data-rule]');
    expect(items.length).toBe(5);
    expect(Array.from(items).map((i) => i.getAttribute('data-valid'))).toEqual([
      'false',
      'false',
      'false',
      'false',
      'false',
    ]);
    expect(submitDisabled()).toBe(true);
    expect(q(root, 'register-submit-btn').textContent?.trim()).toBe('Sign up');
  });

  it('AC-2: first/last name boundary — 16 chars OK, 17 chars blocked, whitespace-only blocked', () => {
    fill({ first: 'A'.repeat(16), last: 'B'.repeat(16) });
    expect(rule('first_name')).toBe('true');
    expect(rule('last_name')).toBe('true');
    expect(submitDisabled()).toBe(false);

    fill({ first: 'A'.repeat(17) });
    expect(rule('first_name')).toBe('false');
    expect(submitDisabled()).toBe(true);

    fill({ first: 'Alice', last: 'B'.repeat(17) });
    expect(rule('last_name')).toBe('false');
    expect(submitDisabled()).toBe(true);

    fill({ last: '   ' });
    expect(rule('last_name')).toBe('false');
    expect(submitDisabled()).toBe(true);
  });

  it('AC-2: username rules — digits, underscore, Hebrew, 3 and 33 chars blocked; 4 and 32 letters allowed', () => {
    for (const bad of ['user123', 'Ali_ce', 'אליס', 'Abc', 'A'.repeat(33), 'Ali ce']) {
      fill({ username: bad });
      expect(rule('username'), `username=${bad}`).toBe('false');
      expect(submitDisabled(), `username=${bad}`).toBe(true);
    }
    for (const good of ['Abcd', 'A'.repeat(32)]) {
      fill({ username: good });
      expect(rule('username'), `username=${good}`).toBe('true');
      expect(submitDisabled(), `username=${good}`).toBe(false);
    }
  });

  it('AC-2: password rules — 3 / 17 chars, each missing class, disallowed # (and other specials) are blocked', () => {
    const bad: Record<string, string> = {
      tooShort3: 'aB1',
      tooLong17: 'aB1!aB1!aB1!aB1!a',
      noUpper: 'pass1!',
      noLower: 'PASS1!',
      noDigit: 'Passw!',
      noSpecial: 'Pass12',
      hashSpecial: 'Pass1#',
      hashAmongValid: 'Pass1!#',
      underscore: 'Pass1_!',
      space: 'Pa ss1!',
      hebrew: 'Pass1!א',
    };
    for (const [label, pwd] of Object.entries(bad)) {
      fill({ password: pwd });
      expect(rule('password'), label).toBe('false');
      expect(submitDisabled(), label).toBe(true);
    }
    for (const pwd of ['aB1!', 'aB1!aB1!aB1!aB1!', 'Pass1@', 'Pass1$', 'Pass1%', 'Pass1*', 'Pass1?', 'Pass1&']) {
      fill({ password: pwd });
      expect(rule('password'), pwd).toBe('true');
      expect(submitDisabled(), pwd).toBe(false);
    }
  });

  it('AC-2: email rules — missing @, double dots, spaces, >50 chars blocked', () => {
    for (const bad of ['plain', 'a@b', 'a@@b.com', 'a@b..com', 'a @b.com', '@b.com', `${'x'.repeat(45)}@b.com`]) {
      fill({ email: bad });
      expect(rule('email'), bad).toBe('false');
      expect(submitDisabled(), bad).toBe(true);
    }
    fill({ email: 'a@b.co' });
    expect(rule('email')).toBe('true');
  });

  it('AC-1/AC-2: a single invalid field never leaves the other 4 indicators red', () => {
    fill({ password: 'nope' });
    expect(['first_name', 'last_name', 'email', 'username'].map(rule)).toEqual([
      'true',
      'true',
      'true',
      'true',
    ]);
    expect(rule('password')).toBe('false');
  });

  it('AC-2: forced submit event with invalid form performs NO HTTP request', () => {
    fill({ password: 'weak' });
    submitForm();
    httpMock.expectNone('/api/auth/register');
    expect(overlay.active()).toBe(false);
  });

  it('AC-3: defaults preferred_language to "he" (Hebrew default) and trims names/email', () => {
    TestBed.resetTestingModule();
    localStorage.clear();
    TestBed.configureTestingModule({
      imports: [RegisterPageComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    httpMock = TestBed.inject(HttpTestingController);
    router = TestBed.inject(Router);
    vi.spyOn(router, 'navigate').mockResolvedValue(true);
    fixture = TestBed.createComponent(RegisterPageComponent);
    fixture.detectChanges();
    root = fixture.nativeElement as HTMLElement;

    fill({ first: '  Alice ', last: ' Rider  ', email: ' alice@example.com ' });
    submitForm();
    const req = httpMock.expectOne('/api/auth/register');
    expect(req.request.body).toEqual({
      first_name: 'Alice',
      last_name: 'Rider',
      email: 'alice@example.com',
      username: 'AliceRider',
      password: 'Pass1!',
      preferred_language: 'he',
    });
    req.flush(MOCK_REGISTER_RESPONSE);
  });

  it('AC-3: double submit while request is in-flight sends exactly one request; no overlay; navigates to /login only on success', () => {
    const nav = vi.spyOn(router, 'navigate').mockResolvedValue(true);
    fill();
    submitForm();
    submitForm();
    const reqs = httpMock.match('/api/auth/register');
    expect(reqs.length).toBe(1);
    expect(overlay.active()).toBe(false);
    expect(nav).not.toHaveBeenCalled();
    reqs[0]?.flush(MOCK_REGISTER_RESPONSE);
    expect(nav).toHaveBeenCalledTimes(1);
    expect(nav).toHaveBeenCalledWith(['/login']);
  });

  it('AC-4: duplicate username vs duplicate email are distinct, flag the right field, keep form values, and do not navigate', () => {
    const nav = vi.spyOn(router, 'navigate').mockResolvedValue(true);
    fill();

    submitForm();
    httpMock
      .expectOne('/api/auth/register')
      .flush({ code: 'USERNAME_TAKEN', message: 'x' }, { status: 409, statusText: 'Conflict' });
    fixture.detectChanges();
    const usernameMsg = q(root, 'register-server-error').textContent?.trim();
    expect(q(root, 'register-username').getAttribute('aria-invalid')).toBe('true');
    expect(q(root, 'register-email').getAttribute('aria-invalid')).not.toBe('true');

    submitForm();
    httpMock
      .expectOne('/api/auth/register')
      .flush({ code: 'EMAIL_TAKEN', message: 'x' }, { status: 409, statusText: 'Conflict' });
    fixture.detectChanges();
    const emailMsg = q(root, 'register-server-error').textContent?.trim();
    expect(q(root, 'register-email').getAttribute('aria-invalid')).toBe('true');
    expect(q(root, 'register-username').getAttribute('aria-invalid')).not.toBe('true');

    expect(usernameMsg).toBeTruthy();
    expect(emailMsg).toBeTruthy();
    expect(usernameMsg).not.toBe(emailMsg);
    expect(q<HTMLInputElement>(root, 'register-username').value).toBe('AliceRider');
    expect(q<HTMLInputElement>(root, 'register-email').value).toBe('alice@example.com');
    expect(nav).not.toHaveBeenCalled();
    expect(submitDisabled()).toBe(false); // can retry after fix
  });

  it('AC-4: server error banner clears as soon as the user edits a field', () => {
    fill();
    submitForm();
    httpMock
      .expectOne('/api/auth/register')
      .flush({ code: 'USERNAME_TAKEN', message: 'x' }, { status: 409, statusText: 'Conflict' });
    fixture.detectChanges();
    expect(maybe(root, 'register-server-error')).not.toBeNull();
    setInputValue(q<HTMLInputElement>(root, 'register-username'), 'AliceRider2');
    fixture.detectChanges();
    expect(maybe(root, 'register-server-error')).toBeNull();
  });

  it('AC-4: 429 with Retry-After renders the seconds; 429 without Retry-After renders generic rate-limit; network error (0) renders unavailable — all distinct from validation', () => {
    fill();
    const messages: string[] = [];

    submitForm();
    httpMock.expectOne('/api/auth/register').flush(
      { code: 'RATE_LIMITED', message: 'slow', details: { retry_after_seconds: 45 } },
      { status: 429, statusText: 'Too Many', headers: { 'Retry-After': '45' } },
    );
    fixture.detectChanges();
    messages.push(q(root, 'register-server-error').textContent?.trim() ?? '');
    expect(messages[0]).toContain('45');

    submitForm();
    httpMock
      .expectOne('/api/auth/register')
      .flush({ code: 'RATE_LIMITED', message: 'slow' }, { status: 429, statusText: 'Too Many' });
    fixture.detectChanges();
    messages.push(q(root, 'register-server-error').textContent?.trim() ?? '');

    submitForm();
    httpMock.expectOne('/api/auth/register').error(new ProgressEvent('error'), { status: 0 });
    fixture.detectChanges();
    messages.push(q(root, 'register-server-error').textContent?.trim() ?? '');

    submitForm();
    httpMock
      .expectOne('/api/auth/register')
      .flush({ code: 'VALIDATION_ERROR', message: 'bad' }, { status: 422, statusText: 'Unprocessable' });
    fixture.detectChanges();
    messages.push(q(root, 'register-server-error').textContent?.trim() ?? '');

    for (const m of messages) {
      expect(m).not.toMatch(/\{\{|auth\.|shared\./); // never a raw key
      expect(m.length).toBeGreaterThan(5);
    }
    expect(new Set(messages).size).toBe(4);
    expect(overlay.active()).toBe(false);
  });

  it('AC-6: legal + login links exist in both languages with identical hrefs', () => {
    for (const lang of ['en', 'he'] as const) {
      i18n.setLanguage(lang, { syncServer: false, broadcast: false });
      fixture.detectChanges();
      expect(q<HTMLAnchorElement>(root, 'register-login-link').getAttribute('href')).toBe('/login');
      expect(q<HTMLAnchorElement>(root, 'register-legal-link').getAttribute('href')).toBe(
        '/privacy-and-terms-of-use',
      );
    }
  });

  it('AC-109/AC-110: runtime en<->he switch keeps ALL five typed values, checklist state and gating, relabels live, no raw keys', () => {
    fill();
    const enLabel = q(root, 'register-submit-btn').textContent?.trim();
    const enChecklist = root.querySelector('[data-testid="register-checklist"]')?.textContent;

    i18n.setLanguage('he', { syncServer: false, broadcast: false });
    fixture.detectChanges();

    expect(q<HTMLInputElement>(root, 'register-first-name').value).toBe('Alice');
    expect(q<HTMLInputElement>(root, 'register-last-name').value).toBe('Rider');
    expect(q<HTMLInputElement>(root, 'register-email').value).toBe('alice@example.com');
    expect(q<HTMLInputElement>(root, 'register-username').value).toBe('AliceRider');
    expect(q<HTMLInputElement>(root, 'register-password').value).toBe('Pass1!');
    expect(submitDisabled()).toBe(false);
    expect(rule('password')).toBe('true');

    const heLabel = q(root, 'register-submit-btn').textContent?.trim();
    expect(heLabel).not.toBe(enLabel);
    expect(heLabel).toMatch(/[\u0590-\u05FF]/);
    expect(root.querySelector('[data-testid="register-checklist"]')?.textContent).not.toBe(enChecklist);
    expect(root.textContent).not.toMatch(/\bauth\.[a-z]+\.[A-Za-z.]+/);
    expect(document.documentElement.getAttribute('dir')).toBe('rtl');
    expect(document.documentElement.getAttribute('lang')).toBe('he');

    i18n.setLanguage('en', { syncServer: false, broadcast: false });
    fixture.detectChanges();
    expect(document.documentElement.getAttribute('dir')).toBe('ltr');
    expect(q(root, 'register-submit-btn').textContent?.trim()).toBe(enLabel);
    expect(q<HTMLInputElement>(root, 'register-password').value).toBe('Pass1!');
  });
});

describe('QA LoginPageComponent flows (AC-6..AC-8, AC-11, AC-49, AC-109)', () => {
  let httpMock: HttpTestingController;
  let router: Router;
  let i18n: I18nService;
  let overlay: LoadingOverlayService;
  let authState: AuthStateService;
  let health: HealthMonitorService;
  let fixture: ComponentFixture<LoginPageComponent>;
  let root: HTMLElement;

  function setup(opts: { autoHealth?: boolean; seedPending?: boolean } = {}): void {
    TestBed.resetTestingModule();
    localStorage.clear();
    if (opts.seedPending) {
      localStorage.setItem(
        LOGOUT_PENDING_STORAGE_KEY,
        JSON.stringify({
          sessionId: MOCK_LOGIN_RESPONSE.session_id,
          failedAt: '2026-12-03T00:00:00Z',
          attempts: 1,
        }),
      );
    }
    TestBed.configureTestingModule({
      imports: [LoginPageComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    httpMock = TestBed.inject(HttpTestingController);
    router = TestBed.inject(Router);
    i18n = TestBed.inject(I18nService);
    overlay = TestBed.inject(LoadingOverlayService);
    authState = TestBed.inject(AuthStateService);
    health = TestBed.inject(HealthMonitorService);
    i18n.setLanguage('en', { syncServer: false, broadcast: false });
    fixture = TestBed.createComponent(LoginPageComponent);
    fixture.componentRef.setInput('autoStartHealthMonitor', opts.autoHealth ?? false);
    fixture.detectChanges();
    root = fixture.nativeElement as HTMLElement;
  }

  function login(username: string, password: string): void {
    setInputValue(q<HTMLInputElement>(root, 'login-username'), username);
    setInputValue(q<HTMLInputElement>(root, 'login-password'), password);
    fixture.detectChanges();
    q<HTMLFormElement>(root, 'login-form').dispatchEvent(new Event('submit'));
    fixture.detectChanges();
  }

  afterEach(() => {
    health?.stop();
    httpMock.verify();
    localStorage.clear();
  });

  it('AC-7: Sign in is disabled for empty, whitespace-only username and empty password; label is "Sign in"', () => {
    setup();
    const btn = q<HTMLButtonElement>(root, 'login-submit-btn');
    expect(btn.textContent?.trim()).toBe('Sign in');
    expect(btn.disabled).toBe(true);
    setInputValue(q<HTMLInputElement>(root, 'login-username'), '   ');
    setInputValue(q<HTMLInputElement>(root, 'login-password'), 'x');
    fixture.detectChanges();
    expect(btn.disabled).toBe(true);
    setInputValue(q<HTMLInputElement>(root, 'login-username'), 'Alice');
    setInputValue(q<HTMLInputElement>(root, 'login-password'), '');
    fixture.detectChanges();
    expect(btn.disabled).toBe(true);
    login('Alice', 'x');
    httpMock.expectOne('/api/auth/login').flush(MOCK_LOGIN_RESPONSE);
  });

  it('AC-7: forced submit with empty fields performs NO HTTP request', () => {
    setup();
    q<HTMLFormElement>(root, 'login-form').dispatchEvent(new Event('submit'));
    httpMock.expectNone('/api/auth/login');
  });

  it('AC-7/AC-49: successful login navigates to /track-map exactly once, updates auth signal, overlay never used, double-submit sends one request', () => {
    setup();
    const nav = vi.spyOn(router, 'navigate').mockResolvedValue(true);
    const show = vi.spyOn(overlay, 'show');
    const track = vi.spyOn(overlay, 'track');
    login('Alice', 'Pass1!');
    q<HTMLFormElement>(root, 'login-form').dispatchEvent(new Event('submit'));
    const reqs = httpMock.match('/api/auth/login');
    expect(reqs.length).toBe(1);
    expect(q<HTMLButtonElement>(root, 'login-submit-btn').disabled).toBe(true);
    reqs[0]?.flush(MOCK_LOGIN_RESPONSE);
    fixture.detectChanges();
    expect(authState.isAuthenticated()).toBe(true);
    expect(nav).toHaveBeenCalledTimes(1);
    expect(nav).toHaveBeenCalledWith(['/track-map']);
    expect(show).not.toHaveBeenCalled();
    expect(track).not.toHaveBeenCalled();
    expect(overlay.active()).toBe(false);
  });

  it('AC-8: the three failure classes (unknown user 401, wrong password 401, inactive 401/403) render byte-identical error DOM + mailto, and never navigate', () => {
    setup({ autoHealth: true });
    httpMock
      .expectOne('/api/config/public')
      .flush({ ...MOCK_PUBLIC_CONFIG_RESPONSE, support_email: 'support@ontrack.example' });
    health.stop();
    for (const r of httpMock.match('/api/health')) {
      r.flush(MOCK_HEALTH_RESPONSE);
    }
    const nav = vi.spyOn(router, 'navigate').mockResolvedValue(true);

    const snapshots: string[] = [];
    const variants: [number, string][] = [
      [401, 'INVALID_CREDENTIALS'], // unknown user
      [401, 'INVALID_CREDENTIALS'], // wrong password
      [401, 'INVALID_CREDENTIALS'], // inactive (backend collapses to the same response)
      [403, 'ACCOUNT_INACTIVE'], // defensive: explicit inactive code
      [401, 'UNAUTHORIZED'],
    ];
    for (const [status, code] of variants) {
      login('Someone', 'Pass1!');
      httpMock
        .expectOne('/api/auth/login')
        .flush({ code, message: 'details that must not leak' }, { status, statusText: 'x' });
      fixture.detectChanges();
      snapshots.push(q(root, 'login-error-banner').innerHTML.replace(/<!--[\s\S]*?-->/g, ''));
    }
    expect(new Set(snapshots).size).toBe(1);
    expect(snapshots[0]).not.toContain('details that must not leak');
    expect(snapshots[0]).not.toMatch(/inactive|not found|exist|wrong/i);
    expect(q(root, 'login-error-banner').textContent).toContain('* Invalid username or password');
    const link = q<HTMLAnchorElement>(root, 'login-forgot-password-support');
    expect(link.textContent?.trim()).toBe('Forgot password? contact support');
    expect(link.getAttribute('href')).toBe('mailto:support@ontrack.example');
    expect(nav).not.toHaveBeenCalled();
    expect(authState.isAuthenticated()).toBe(false);
  });

  it('AC-8: error is cleared when a new attempt starts and in Hebrew the same message renders translated', () => {
    setup();
    login('A', 'b');
    httpMock
      .expectOne('/api/auth/login')
      .flush({ code: 'INVALID_CREDENTIALS', message: 'x' }, { status: 401, statusText: 'x' });
    fixture.detectChanges();
    const enText = q(root, 'login-error-banner').textContent?.trim();

    i18n.setLanguage('he', { syncServer: false, broadcast: false });
    fixture.detectChanges();
    const heText = q(root, 'login-error-banner').textContent?.trim();
    expect(heText).not.toBe(enText);
    expect(heText).toMatch(/[\u0590-\u05FF]/);
    expect(q<HTMLInputElement>(root, 'login-username').value).toBe('A');

    q<HTMLFormElement>(root, 'login-form').dispatchEvent(new Event('submit'));
    fixture.detectChanges();
    expect(maybe(root, 'login-error-banner')).toBeNull();
    httpMock.expectOne('/api/auth/login').flush(MOCK_LOGIN_RESPONSE);
  });

  it('AC-8: 429 login shows rate-limit message WITHOUT the forgot-password link (not an auth failure)', () => {
    setup();
    login('A', 'b');
    httpMock.expectOne('/api/auth/login').flush(
      { code: 'RATE_LIMITED', message: 'x', details: { retry_after_seconds: 12 } },
      { status: 429, statusText: 'Too Many', headers: { 'Retry-After': '12' } },
    );
    fixture.detectChanges();
    expect(q(root, 'login-error-banner').textContent).toContain('12');
    expect(q(root, 'login-error-banner').textContent).not.toContain('Invalid username');
    expect(maybe(root, 'login-forgot-password-support')).toBeNull();
  });

  it('AC-8: a 500 login failure never claims "Invalid username or password" and shows no raw key', () => {
    setup();
    login('A', 'b');
    httpMock
      .expectOne('/api/auth/login')
      .flush({ code: 'INTERNAL_ERROR', message: 'boom' }, { status: 500, statusText: 'Server Error' });
    fixture.detectChanges();
    const text = q(root, 'login-error-banner').textContent ?? '';
    expect(text).not.toContain('Invalid username or password');
    expect(text).not.toMatch(/shared\.errors|auth\./);
    expect(text.trim().length).toBeGreaterThan(5);
  });

  it('AC-6: register + legal links present in both languages', () => {
    setup();
    for (const lang of ['en', 'he'] as const) {
      i18n.setLanguage(lang, { syncServer: false, broadcast: false });
      fixture.detectChanges();
      expect(q<HTMLAnchorElement>(root, 'login-register-link').getAttribute('href')).toBe('/register');
      expect(q<HTMLAnchorElement>(root, 'login-legal-link').getAttribute('href')).toBe(
        '/privacy-and-terms-of-use',
      );
    }
  });

  it('AC-11: with no pending logout neither banner nor notice is rendered', () => {
    setup();
    expect(maybe(root, 'logout-pending-banner')).toBeNull();
    expect(maybe(root, 'login-local-logout-notice')).toBeNull();
  });

  it('AC-11: retry via retryPendingLogout() uses expected_session_id, fires one request per click, retry button disabled while in-flight, overlay untouched; banner stays on network failure', () => {
    setup({ seedPending: true });
    const retrySpy = vi.spyOn(authState, 'retryPendingLogout');
    const show = vi.spyOn(overlay, 'show');
    const track = vi.spyOn(overlay, 'track');

    const btn = q<HTMLButtonElement>(root, 'retry-pending-logout-btn');
    btn.click();
    btn.click();
    fixture.detectChanges();
    expect(btn.disabled).toBe(true);
    const reqs = httpMock.match('/api/auth/logout');
    expect(reqs.length).toBe(1);
    expect(retrySpy).toHaveBeenCalledTimes(1);
    expect(reqs[0]?.request.body).toEqual({ expected_session_id: MOCK_LOGIN_RESPONSE.session_id });
    reqs[0]?.error(new ProgressEvent('error'), { status: 0 });
    fixture.detectChanges();

    expect(maybe(root, 'logout-pending-banner')).not.toBeNull();
    expect(btn.disabled).toBe(false);
    expect(authState.logoutPending()).not.toBeNull();
    expect(authState.isAuthenticated()).toBe(false);
    expect(show).not.toHaveBeenCalled();
    expect(track).not.toHaveBeenCalled();
    expect(overlay.active()).toBe(false);
  });

  it('AC-11: stale retry ignored by the server (still 200 logout confirmation) clears the banner without authenticating', () => {
    setup({ seedPending: true });
    q<HTMLButtonElement>(root, 'retry-pending-logout-btn').click();
    httpMock.expectOne('/api/auth/logout').flush(MOCK_LOGOUT_RESPONSE);
    fixture.detectChanges();
    expect(authState.logoutPending()).toBeNull();
    expect(maybe(root, 'logout-pending-banner')).toBeNull();
    expect(authState.isAuthenticated()).toBe(false);
    expect(localStorage.getItem(LOGOUT_PENDING_STORAGE_KEY)).toBeNull();
  });

  it('AC-11: dismissing the local-logout notice persists across language switch and does not drop pending banner or storage record', () => {
    setup({ seedPending: true });
    expect(maybe(root, 'login-local-logout-notice')).not.toBeNull();
    q<HTMLButtonElement>(root, 'dismiss-local-logout-notice-btn').click();
    fixture.detectChanges();
    i18n.setLanguage('he', { syncServer: false, broadcast: false });
    fixture.detectChanges();
    expect(maybe(root, 'login-local-logout-notice')).toBeNull();
    expect(maybe(root, 'logout-pending-banner')).not.toBeNull();
    expect(localStorage.getItem(LOGOUT_PENDING_STORAGE_KEY)).not.toBeNull();
    expect(q(root, 'logout-pending-banner').textContent).toMatch(/[\u0590-\u05FF]/);
  });

  it('AC-109: toggling he<->en keeps typed credentials, flips placeholder + button labels, no raw keys', () => {
    setup();
    setInputValue(q<HTMLInputElement>(root, 'login-username'), 'Eyal');
    setInputValue(q<HTMLInputElement>(root, 'login-password'), 'Secret1!');
    fixture.detectChanges();
    const enPlaceholder = q<HTMLInputElement>(root, 'login-username').getAttribute('placeholder');

    i18n.setLanguage('he', { syncServer: false, broadcast: false });
    fixture.detectChanges();
    expect(q<HTMLInputElement>(root, 'login-username').value).toBe('Eyal');
    expect(q<HTMLInputElement>(root, 'login-password').value).toBe('Secret1!');
    expect(q<HTMLInputElement>(root, 'login-username').getAttribute('placeholder')).not.toBe(
      enPlaceholder,
    );
    expect(q(root, 'login-submit-btn').textContent).toMatch(/[\u0590-\u05FF]/);
    expect(q<HTMLButtonElement>(root, 'login-submit-btn').disabled).toBe(false);
    expect(root.textContent).not.toMatch(/\bauth\.[a-z]+\.[A-Za-z.]+/);
    expect(document.documentElement.getAttribute('dir')).toBe('rtl');
  });
});
