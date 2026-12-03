import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { Router, provideRouter } from '@angular/router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AuthStateService, guestGuard } from '../../core/auth';
import { HealthMonitorService } from '../../core/health';
import { I18nService } from '../../core/i18n';
import { LoadingOverlayService } from '../../core/loading';
import {
  LOGOUT_PENDING_STORAGE_KEY,
  MOCK_HEALTH_RESPONSE,
  MOCK_LOGIN_RESPONSE,
  MOCK_LOGOUT_RESPONSE,
  MOCK_PUBLIC_CONFIG_RESPONSE,
} from '../../shared/contracts';
import { AUTH_ROUTES } from './auth.routes';
import { LoginPageComponent } from './login-page.component';

function setInputValue(el: HTMLInputElement, value: string): void {
  el.value = value;
  el.dispatchEvent(new Event('input'));
}

describe('LoginPageComponent & AUTH_ROUTES (AC-6..AC-8, AC-11..AC-12, AC-48..AC-49, AC-109..AC-110)', () => {
  let httpMock: HttpTestingController;
  let router: Router;
  let authState: AuthStateService;
  let healthMonitor: HealthMonitorService;
  let i18n: I18nService;
  let loadingOverlay: LoadingOverlayService;

  beforeEach(() => {
    localStorage.clear();
    document.documentElement.removeAttribute('lang');
    document.documentElement.removeAttribute('dir');

    TestBed.configureTestingModule({
      imports: [LoginPageComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });

    httpMock = TestBed.inject(HttpTestingController);
    router = TestBed.inject(Router);
    authState = TestBed.inject(AuthStateService);
    healthMonitor = TestBed.inject(HealthMonitorService);
    i18n = TestBed.inject(I18nService);
    loadingOverlay = TestBed.inject(LoadingOverlayService);
  });

  afterEach(() => {
    healthMonitor.stop();
    httpMock.verify();
    localStorage.clear();
  });

  function flushInitialHealthRequests(supportEmail = 'help@ontrack.co.il'): void {
    httpMock
      .expectOne('/api/config/public')
      .flush({ ...MOCK_PUBLIC_CONFIG_RESPONSE, support_email: supportEmail });
    healthMonitor.stop();
    for (const req of httpMock.match('/api/health')) {
      req.flush(MOCK_HEALTH_RESPONSE);
    }
  }

  it('AC-12: configures AUTH_ROUTES for login and register protected by guestGuard', () => {
    const loginRoute = AUTH_ROUTES.find((route) => route.path === 'login');
    const registerRoute = AUTH_ROUTES.find((route) => route.path === 'register');

    expect(loginRoute?.canActivate).toContain(guestGuard);
    expect(registerRoute?.canActivate).toContain(guestGuard);
  });

  it('AC-6, AC-7 & AC-49: disables Sign in when either field is empty, authenticates via AuthStateService, navigates to /track-map, and never invokes LoadingOverlayService', () => {
    const navSpy = vi.spyOn(router, 'navigate').mockResolvedValue(true);
    const overlayShowSpy = vi.spyOn(loadingOverlay, 'show');
    const overlayTrackSpy = vi.spyOn(loadingOverlay, 'track');

    i18n.setLanguage('en', { syncServer: false, broadcast: false });

    const fixture = TestBed.createComponent(LoginPageComponent);
    fixture.detectChanges();
    flushInitialHealthRequests();

    const root = fixture.nativeElement as HTMLElement;
    const usernameInput = root.querySelector('[data-testid="login-username"]') as HTMLInputElement;
    const passwordInput = root.querySelector('[data-testid="login-password"]') as HTMLInputElement;
    const submitBtn = root.querySelector('[data-testid="login-submit-btn"]') as HTMLButtonElement;

    // AC-6: nav links present
    expect(
      (root.querySelector('[data-testid="login-register-link"]') as HTMLAnchorElement).getAttribute(
        'href',
      ),
    ).toBe('/register');
    expect(
      (root.querySelector('[data-testid="login-legal-link"]') as HTMLAnchorElement).getAttribute(
        'href',
      ),
    ).toBe('/privacy-and-terms-of-use');

    // AC-7: disabled when empty or only one field populated
    expect(submitBtn.disabled).toBe(true);
    setInputValue(usernameInput, 'EyalRider');
    fixture.detectChanges();
    expect(submitBtn.disabled).toBe(true);

    setInputValue(usernameInput, '');
    setInputValue(passwordInput, 'Pass1!');
    fixture.detectChanges();
    expect(submitBtn.disabled).toBe(true);

    // Both populated -> enabled
    setInputValue(usernameInput, 'EyalRider');
    fixture.detectChanges();
    expect(submitBtn.disabled).toBe(false);

    // Submit login
    (root.querySelector('[data-testid="login-form"]') as HTMLFormElement).dispatchEvent(
      new Event('submit'),
    );
    fixture.detectChanges();

    // AC-49: global spinner MUST NOT activate during login
    expect(loadingOverlay.active()).toBe(false);
    expect(overlayShowSpy).not.toHaveBeenCalled();
    expect(overlayTrackSpy).not.toHaveBeenCalled();

    const loginReq = httpMock.expectOne('/api/auth/login');
    expect(loginReq.request.method).toBe('POST');
    expect(loginReq.request.body).toEqual({
      username: 'EyalRider',
      password: 'Pass1!',
    });
    loginReq.flush(MOCK_LOGIN_RESPONSE);
    fixture.detectChanges();

    expect(authState.isAuthenticated()).toBe(true);
    expect(navSpy).toHaveBeenCalledWith(['/track-map']);
    expect(loadingOverlay.active()).toBe(false);
  });

  it('AC-8: renders identical anti-enumeration error and reveals support mailto link for unknown user, wrong password, and inactive account', () => {
    i18n.setLanguage('en', { syncServer: false, broadcast: false });

    const fixture = TestBed.createComponent(LoginPageComponent);
    fixture.detectChanges();
    flushInitialHealthRequests('support@ontrack-israel.org');

    const root = fixture.nativeElement as HTMLElement;
    const usernameInput = root.querySelector('[data-testid="login-username"]') as HTMLInputElement;
    const passwordInput = root.querySelector('[data-testid="login-password"]') as HTMLInputElement;
    const form = root.querySelector('[data-testid="login-form"]') as HTMLFormElement;

    const triggerFailure = (username: string, code: string) => {
      setInputValue(usernameInput, username);
      setInputValue(passwordInput, 'Pass1!');
      fixture.detectChanges();
      form.dispatchEvent(new Event('submit'));
      fixture.detectChanges();

      httpMock
        .expectOne('/api/auth/login')
        .flush({ code, message: 'denied' }, { status: 401, statusText: 'Unauthorized' });
      fixture.detectChanges();

      const errorText = root
        .querySelector('[data-testid="login-error-banner"] .ot-auth-alert__message')
        ?.textContent?.trim();
      const supportLink = root.querySelector(
        '[data-testid="login-forgot-password-support"]',
      ) as HTMLAnchorElement | null;

      return {
        errorText,
        supportText: supportLink?.textContent?.trim(),
        supportHref: supportLink?.getAttribute('href'),
      };
    };

    const unknownUser = triggerFailure('UnknownUser', 'INVALID_CREDENTIALS');
    const wrongPassword = triggerFailure('EyalRider', 'INVALID_CREDENTIALS');
    const inactiveUser = triggerFailure('InactiveRider', 'ACCOUNT_INACTIVE');

    expect(unknownUser.errorText).toBe('* Invalid username or password');
    expect(wrongPassword.errorText).toBe('* Invalid username or password');
    expect(inactiveUser.errorText).toBe('* Invalid username or password');

    expect(unknownUser.supportText).toBe('Forgot password? contact support');
    expect(unknownUser.supportHref).toBe('mailto:support@ontrack-israel.org');
    expect(wrongPassword.supportHref).toBe('mailto:support@ontrack-israel.org');
    expect(inactiveUser.supportHref).toBe('mailto:support@ontrack-israel.org');
  });

  it('AC-11: renders non-confirmed local logout banner + manual retry button and dismissible notice when logout_pending is active', () => {
    const pendingRecord = {
      sessionId: MOCK_LOGIN_RESPONSE.session_id,
      failedAt: '2026-12-03T00:00:00Z',
      attempts: 1,
    };
    localStorage.setItem(LOGOUT_PENDING_STORAGE_KEY, JSON.stringify(pendingRecord));

    // Re-create TestBed after seeding localStorage so AuthStateService picks up logoutPending on init
    TestBed.resetTestingModule();
    TestBed.configureTestingModule({
      imports: [LoginPageComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    httpMock = TestBed.inject(HttpTestingController);
    authState = TestBed.inject(AuthStateService);
    healthMonitor = TestBed.inject(HealthMonitorService);
    i18n = TestBed.inject(I18nService);
    loadingOverlay = TestBed.inject(LoadingOverlayService);
    i18n.setLanguage('en', { syncServer: false, broadcast: false });

    const fixture = TestBed.createComponent(LoginPageComponent);
    fixture.componentRef.setInput('autoStartHealthMonitor', false);
    fixture.detectChanges();

    const root = fixture.nativeElement as HTMLElement;
    expect(root.querySelector('[data-testid="login-local-logout-notice"]')).not.toBeNull();
    expect(root.querySelector('[data-testid="logout-pending-banner"]')).not.toBeNull();
    expect(
      root.querySelector('[data-testid="logout-pending-attempts"]')?.textContent?.trim(),
    ).toContain('1');

    // Dismiss the local logout notice -> notice disappears while logout-pending banner remains
    (
      root.querySelector('[data-testid="dismiss-local-logout-notice-btn"]') as HTMLButtonElement
    ).click();
    fixture.detectChanges();
    expect(root.querySelector('[data-testid="login-local-logout-notice"]')).toBeNull();
    expect(root.querySelector('[data-testid="logout-pending-banner"]')).not.toBeNull();

    // First manual retry fails -> attempts increments to 2 and banner stays visible
    (root.querySelector('[data-testid="retry-pending-logout-btn"]') as HTMLButtonElement).click();
    fixture.detectChanges();
    expect(loadingOverlay.active()).toBe(false);

    const retryReq1 = httpMock.expectOne('/api/auth/logout');
    expect(retryReq1.request.body).toEqual({ expected_session_id: MOCK_LOGIN_RESPONSE.session_id });
    retryReq1.flush({ code: 'INTERNAL_ERROR', message: 'down' }, { status: 500, statusText: 'Down' });
    fixture.detectChanges();

    expect(root.querySelector('[data-testid="logout-pending-banner"]')).not.toBeNull();
    expect(
      root.querySelector('[data-testid="logout-pending-attempts"]')?.textContent?.trim(),
    ).toContain('2');
    expect(
      root.querySelector('[data-testid="logout-retry-feedback"]')?.textContent?.trim(),
    ).toContain('still unreachable');

    // Second manual retry succeeds -> banner clears and confirmation message shown
    (root.querySelector('[data-testid="retry-pending-logout-btn"]') as HTMLButtonElement).click();
    fixture.detectChanges();

    const retryReq2 = httpMock.expectOne('/api/auth/logout');
    expect(retryReq2.request.body).toEqual({ expected_session_id: MOCK_LOGIN_RESPONSE.session_id });
    retryReq2.flush(MOCK_LOGOUT_RESPONSE);
    fixture.detectChanges();

    expect(authState.logoutPending()).toBeNull();
    expect(root.querySelector('[data-testid="logout-pending-banner"]')).toBeNull();
    expect(
      root.querySelector('[data-testid="logout-retry-feedback"]')?.textContent?.trim(),
    ).toContain('confirmed');
  });

  it('AC-109 & AC-110: switches RTL (he) <-> LTR (en) at runtime without losing typed credentials', () => {
    const fixture = TestBed.createComponent(LoginPageComponent);
    fixture.componentRef.setInput('autoStartHealthMonitor', false);
    fixture.detectChanges();

    const root = fixture.nativeElement as HTMLElement;
    const section = root.querySelector('section') as HTMLElement;
    const usernameInput = root.querySelector('[data-testid="login-username"]') as HTMLInputElement;
    const passwordInput = root.querySelector('[data-testid="login-password"]') as HTMLInputElement;

    expect(section.getAttribute('dir')).toBe('rtl');
    setInputValue(usernameInput, 'EyalRider');
    setInputValue(passwordInput, 'Pass1!');
    fixture.detectChanges();

    i18n.setLanguage('en');
    fixture.detectChanges();

    expect(section.getAttribute('dir')).toBe('ltr');
    expect(usernameInput.value).toBe('EyalRider');
    expect(passwordInput.value).toBe('Pass1!');
    expect(root.querySelector('[data-testid="login-submit-btn"]')?.textContent?.trim()).toBe(
      'Sign in',
    );
  });
});
