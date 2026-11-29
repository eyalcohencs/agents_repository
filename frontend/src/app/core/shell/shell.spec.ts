import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { MOCK_AUTH_ME_RESPONSE, MOCK_LOGIN_RESPONSE } from '../../shared/contracts';
import { AuthStateService } from '../auth';
import { HealthMonitorService } from '../health';
import { I18nService } from '../i18n';
import { OtAppShellComponent } from './app-shell.component';

describe('OtAppShellComponent & OtNavbarComponent (AC-11, AC-15, AC-48, AC-102, AC-108, AC-110)', () => {
  let authState: AuthStateService;
  let healthMonitor: HealthMonitorService;
  let i18n: I18nService;
  let httpMock: HttpTestingController;

  beforeEach(() => {
    localStorage.clear();
    TestBed.configureTestingModule({
      imports: [OtAppShellComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    authState = TestBed.inject(AuthStateService);
    healthMonitor = TestBed.inject(HealthMonitorService);
    i18n = TestBed.inject(I18nService);
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    healthMonitor.stop();
    httpMock.verify();
    localStorage.clear();
  });

  it('renders guest shell with language selector and health banner, without authenticated links', () => {
    const fixture = TestBed.createComponent(OtAppShellComponent);
    fixture.componentRef.setInput('autoStartHealthMonitor', false);
    fixture.detectChanges();

    const el = fixture.nativeElement as HTMLElement;
    expect(el.querySelector('ot-language-selector')).not.toBeNull();
    expect(el.querySelector('[data-testid="navbar-user-greeting"]')).toBeNull();
    expect(el.querySelector('[data-testid="navbar-admin-link"]')).toBeNull();
    expect(el.querySelector('[data-testid="navbar-logout-btn"]')).toBeNull();

    // Trigger unhealthy check -> red health banner appears on guest shell
    healthMonitor.checkHealthNow().subscribe();
    httpMock.expectOne('/api/health').flush({}, { status: 503, statusText: 'Down' });
    fixture.detectChanges();

    expect(el.querySelector('.ot-health-banner')).not.toBeNull();
  });

  it('renders authenticated regular user greeting verbatim linking to /my-tracks, contribution badge, My Routes coming-soon (0 HTTP), and hides Admin link', () => {
    i18n.setLanguage('en', { syncServer: false, broadcast: false });
    authState.applyLoginResponse({
      ...MOCK_LOGIN_RESPONSE,
      user: {
        ...MOCK_LOGIN_RESPONSE.user,
        first_name: 'Eyal',
        last_name: 'Cohen',
        user_type: 'regular',
      },
      preferred_language: 'en',
    });

    const fixture = TestBed.createComponent(OtAppShellComponent);
    fixture.componentRef.setInput('autoStartHealthMonitor', false);
    fixture.detectChanges();

    const el = fixture.nativeElement as HTMLElement;
    const greeting = el.querySelector('[data-testid="navbar-user-greeting"]') as HTMLAnchorElement;
    expect(greeting).not.toBeNull();
    expect(greeting.textContent?.trim()).toBe('Hello, Eyal Cohen');
    expect(greeting.getAttribute('href')).toBe('/my-tracks');

    // Contribution badge present
    expect(el.querySelector('ot-contribution-badge')).not.toBeNull();

    // Admin link hidden for regular user
    expect(el.querySelector('[data-testid="navbar-admin-link"]')).toBeNull();

    // Clicking My Routes coming-soon placeholder shows tooltip and sends ZERO HTTP requests
    const myRoutesTrigger = el.querySelector(
      '[data-testid="navbar-my-routes"] button',
    ) as HTMLButtonElement;
    expect(myRoutesTrigger).not.toBeNull();
    myRoutesTrigger.click();
    fixture.detectChanges();
    expect(el.querySelector('.ot-coming-soon__tooltip')).not.toBeNull();
    httpMock.expectNone(() => true);
  });

  it('renders Admin link exclusively for system users and displays local logout failure notice', () => {
    authState.applyAuthMeResponse({
      ...MOCK_AUTH_ME_RESPONSE,
      first_name: 'Eyal',
      last_name: 'Cohen',
      user_type: 'system',
      preferred_language: 'he',
    });

    const fixture = TestBed.createComponent(OtAppShellComponent);
    fixture.componentRef.setInput('autoStartHealthMonitor', false);
    fixture.detectChanges();

    const el = fixture.nativeElement as HTMLElement;
    const adminLink = el.querySelector('[data-testid="navbar-admin-link"]') as HTMLAnchorElement;
    expect(adminLink).not.toBeNull();
    expect(adminLink.getAttribute('href')).toBe('/admin');

    // Click logout and fail backend -> local logout notice appears
    const logoutBtn = el.querySelector('[data-testid="navbar-logout-btn"]') as HTMLButtonElement;
    logoutBtn.click();
    httpMock
      .expectOne('/api/auth/logout')
      .flush({ code: 'INTERNAL_ERROR', message: 'down' }, { status: 500, statusText: 'Error' });
    fixture.detectChanges();

    const notice = el.querySelector('[data-testid="local-logout-notice"]');
    expect(notice).not.toBeNull();

    // Dismiss notice
    (notice?.querySelector('button') as HTMLButtonElement).click();
    fixture.detectChanges();
    expect(el.querySelector('[data-testid="local-logout-notice"]')).toBeNull();
  });
});
