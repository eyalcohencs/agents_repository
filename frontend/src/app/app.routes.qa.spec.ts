import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { By } from '@angular/platform-browser';
import { Router, provideRouter, withComponentInputBinding } from '@angular/router';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import type { AuthMeResponse, UploadConfirmResponse } from './api-client';
import { AppComponent } from './app.component';
import { routes } from './app.routes';
import {
  AuthStateService,
  HealthMonitorService,
  I18nService,
  LoadingOverlayService,
  provideOnTrackCore,
} from './core';
import { UploadModalComponent } from './features/upload';
import {
  MOCK_ADMIN_USERS_RESPONSE,
  MOCK_AUTH_ME_RESPONSE,
  MOCK_CONTRIBUTION_LEVEL_ADVENTURER,
  MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
  MOCK_ENTITLEMENT_DENIED_RESPONSE,
  MOCK_HEALTH_RESPONSE,
  MOCK_PUBLIC_CONFIG_RESPONSE,
  MOCK_UPLOAD_CONFIRM_RESPONSE,
  MOCK_UPLOAD_VALIDATE_RESPONSE,
} from './shared/contracts';

const REGULAR_EXPLORER_ME: AuthMeResponse = {
  ...MOCK_AUTH_ME_RESPONSE,
  user_type: 'regular',
  contribution_level: MOCK_ENTITLEMENT_DENIED_RESPONSE.contribution_level,
};

const SYSTEM_ADMIN_ME: AuthMeResponse = {
  ...MOCK_AUTH_ME_RESPONSE,
  id: 1,
  username: 'SystemAdmin',
  user_type: 'system',
};

describe('T-025 Cross-Feature Routing & App Shell QA Suite', () => {
  let httpMock: HttpTestingController;
  let router: Router;
  let authState: AuthStateService;
  let healthMonitor: HealthMonitorService;
  let loadingOverlay: LoadingOverlayService;
  let i18n: I18nService;

  beforeEach(async () => {
    localStorage.clear();
    await TestBed.configureTestingModule({
      imports: [AppComponent],
      providers: [
        provideRouter(routes, withComponentInputBinding()),
        provideOnTrackCore(),
        provideHttpClientTesting(),
      ],
    }).compileComponents();

    httpMock = TestBed.inject(HttpTestingController);
    router = TestBed.inject(Router);
    authState = TestBed.inject(AuthStateService);
    healthMonitor = TestBed.inject(HealthMonitorService);
    loadingOverlay = TestBed.inject(LoadingOverlayService);
    i18n = TestBed.inject(I18nService);
  });

  afterEach(() => {
    healthMonitor.stop();
    loadingOverlay.reset();
    httpMock.verify();
  });

  function flushShellInit(): void {
    for (const req of httpMock.match('/api/config/public')) {
      req.flush(MOCK_PUBLIC_CONFIG_RESPONSE);
    }
    for (const req of httpMock.match('/api/health')) {
      req.flush(MOCK_HEALTH_RESPONSE);
    }
  }

  it('connects /track-map entitlement CTA -> /my-tracks?upload=1 -> auto-opened upload modal -> cleared URL -> immediate navbar contribution badge update (T-022 -> T-023, AC-58, AC-100)', async () => {
    authState.applyAuthMeResponse(REGULAR_EXPLORER_ME);
    i18n.setLanguage('en', { syncServer: false, broadcast: false });

    const fixture = TestBed.createComponent(AppComponent);
    await router.navigateByUrl('/track-map');
    fixture.detectChanges();
    flushShellInit();

    for (const req of httpMock.match('/api/me/entitlement')) {
      req.flush(MOCK_ENTITLEMENT_DENIED_RESPONSE);
    }
    fixture.detectChanges();

    const host = fixture.nativeElement as HTMLElement;
    const uploadCta = host.querySelector<HTMLAnchorElement>('[data-testid="entitlement-upload-cta"]');
    expect(uploadCta).not.toBeNull();

    // Verify navbar starts at Explorer
    expect(host.querySelector('ot-navbar [data-badge-key="explorer"]')).not.toBeNull();

    // Click Upload CTA -> navigates to /my-tracks?upload=1
    uploadCta!.click();
    await fixture.whenStable();
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.detectChanges();

    // Query param auto-opens upload modal and clears ?upload=1 via replaceUrl
    expect(router.url).toBe('/my-tracks');
    httpMock.expectOne('/api/me/uploads').flush({
      uploads: [],
      entitlement: MOCK_ENTITLEMENT_DENIED_RESPONSE,
      contribution_level: MOCK_ENTITLEMENT_DENIED_RESPONSE.contribution_level,
    });
    fixture.detectChanges();

    expect(host.querySelector('[data-testid="upload-modal-body"]')).not.toBeNull();

    // Validate & confirm GPX inside the auto-opened modal
    const modal = fixture.debugElement.query(By.directive(UploadModalComponent))
      .componentInstance as UploadModalComponent;
    modal.selectFile(new File(['<gpx/>'], 'Carmel_Integration.gpx'));
    fixture.detectChanges();

    httpMock.expectOne('/api/uploads/validate').flush({
      ...MOCK_UPLOAD_VALIDATE_RESPONSE,
      upload_id: 'u-int-1',
      filename: 'Carmel_Integration.gpx',
    });
    fixture.detectChanges();

    host.querySelector<HTMLButtonElement>('[data-difficulty="2"]')?.click();
    fixture.detectChanges();
    host.querySelector<HTMLButtonElement>('[data-testid="upload-confirm-btn"]')?.click();
    fixture.detectChanges();

    const confirmResp: UploadConfirmResponse = {
      ...MOCK_UPLOAD_CONFIRM_RESPONSE,
      upload_id: 'u-int-1',
      filename: 'Carmel_Integration.gpx',
      status: 'ACTIVE',
      credit_state: 'PERMANENT',
      entitlement: {
        ...MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
        contribution_level: MOCK_CONTRIBUTION_LEVEL_ADVENTURER,
      },
    };
    httpMock.expectOne('/api/uploads/u-int-1/confirm').flush(confirmResp, {
      status: 202,
      statusText: 'Accepted',
    });
    fixture.detectChanges();

    // Navbar contribution badge updates immediately to Adventurer without reload
    expect(host.querySelector('ot-navbar [data-badge-key="adventurer"]')).not.toBeNull();

    // Flush immediate post-confirm refresh
    httpMock.expectOne('/api/me/uploads').flush({
      uploads: [
        {
          upload_id: 'u-int-1',
          filename: 'Carmel_Integration.gpx',
          status: 'ACTIVE',
          credit_state: 'PERMANENT',
          overall_difficulty: 2,
          submitted_at: confirmResp.accepted_at,
          processed_at: confirmResp.accepted_at,
        },
      ],
      entitlement: confirmResp.entitlement,
      contribution_level: MOCK_CONTRIBUTION_LEVEL_ADVENTURER,
    });
    fixture.detectChanges();
    expect(loadingOverlay.active()).toBe(false);
  }, 15_000);

  it('enforces guestGuard on /register and adminGuard on /admin deep links, and toggles Admin navbar visibility by role (AC-12, AC-13, AC-38, AC-51)', async () => {
    authState.applyAuthMeResponse(REGULAR_EXPLORER_ME);
    const fixture = TestBed.createComponent(AppComponent);

    await router.navigateByUrl('/register');
    fixture.detectChanges();
    flushShellInit();
    for (const req of httpMock.match('/api/me/entitlement')) {
      req.flush(MOCK_ENTITLEMENT_ALLOWED_RESPONSE);
    }
    expect(router.url).toBe('/track-map');

    for (const adminDeepLink of ['/admin/users', '/admin/playground']) {
      await router.navigateByUrl(adminDeepLink);
      fixture.detectChanges();
      expect(router.url).toBe('/track-map');
    }
    httpMock.expectNone((req) => req.url.startsWith('/api/admin'));

    // Regular user sees no /admin link in navbar
    const host = fixture.nativeElement as HTMLElement;
    expect(host.querySelector('ot-navbar a[href="/admin"]')).toBeNull();

    // System admin accesses deep links directly and sees Admin navbar link
    authState.applyAuthMeResponse(SYSTEM_ADMIN_ME);
    fixture.detectChanges();
    expect(host.querySelector('ot-navbar a[href="/admin"]')).not.toBeNull();

    await router.navigateByUrl('/admin/users');
    fixture.detectChanges();
    expect(router.url).toBe('/admin/users');
    httpMock.expectOne('/api/admin/users').flush(MOCK_ADMIN_USERS_RESPONSE);
    fixture.detectChanges();
    expect(host.querySelector('[data-testid="admin-users-page"]')).not.toBeNull();

    await router.navigateByUrl('/admin/playground');
    fixture.detectChanges();
    expect(router.url).toBe('/admin/playground');
    expect(host.querySelector('[data-testid="admin-playground-page"]')).not.toBeNull();
  });

  it('defaults to Hebrew RTL on clean profile and flips RTL/LTR at runtime inside OtAppShellComponent without losing the active route (AC-50, AC-109)', async () => {
    authState.restoreSession().subscribe();
    httpMock
      .expectOne('/api/auth/me')
      .flush({ code: 'UNAUTHORIZED', message: 'Guest' }, { status: 401, statusText: 'Unauthorized' });

    const fixture = TestBed.createComponent(AppComponent);
    await router.navigateByUrl('/privacy-and-terms-of-use');
    fixture.detectChanges();
    flushShellInit();
    fixture.detectChanges();

    expect(document.documentElement.getAttribute('lang')).toBe('he');
    expect(document.documentElement.getAttribute('dir')).toBe('rtl');
    expect(router.url).toBe('/privacy-and-terms-of-use');

    i18n.setLanguage('en', { syncServer: false, broadcast: false });
    fixture.detectChanges();
    expect(document.documentElement.getAttribute('lang')).toBe('en');
    expect(document.documentElement.getAttribute('dir')).toBe('ltr');
    expect(router.url).toBe('/privacy-and-terms-of-use');

    i18n.setLanguage('he', { syncServer: false, broadcast: false });
    fixture.detectChanges();
    expect(document.documentElement.getAttribute('lang')).toBe('he');
    expect(document.documentElement.getAttribute('dir')).toBe('rtl');
  });
});
