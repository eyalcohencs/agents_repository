import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { Router, provideRouter, withComponentInputBinding } from '@angular/router';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import enAdmin from '../assets/i18n/admin/en.json';
import heAdmin from '../assets/i18n/admin/he.json';
import enAuth from '../assets/i18n/auth/en.json';
import heAuth from '../assets/i18n/auth/he.json';
import enMap from '../assets/i18n/map/en.json';
import heMap from '../assets/i18n/map/he.json';
import enShared from '../assets/i18n/shared/en.json';
import heShared from '../assets/i18n/shared/he.json';
import enUpload from '../assets/i18n/upload/en.json';
import heUpload from '../assets/i18n/upload/he.json';
import type { AuthMeResponse } from './api-client';
import { AppComponent } from './app.component';
import { routes } from './app.routes';
import {
  AuthStateService,
  HealthMonitorService,
  LoadingOverlayService,
  provideOnTrackCore,
} from './core';
import {
  MOCK_ADMIN_CONFIG_RESPONSE,
  MOCK_AUTH_ME_RESPONSE,
  MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
  MOCK_HEALTH_RESPONSE,
  MOCK_MY_UPLOADS_RESPONSE,
  MOCK_PUBLIC_CONFIG_RESPONSE,
} from './shared/contracts';

const ADMIN_ME_RESPONSE: AuthMeResponse = {
  ...MOCK_AUTH_ME_RESPONSE,
  id: 1,
  username: 'SystemAdmin',
  first_name: 'Admin',
  last_name: 'User',
  email: 'admin@example.com',
  user_type: 'system',
};

function collectLeafEntries(
  obj: Record<string, unknown>,
  prefix = '',
): Record<string, string> {
  const result: Record<string, string> = {};
  for (const [key, value] of Object.entries(obj)) {
    const path = prefix ? `${prefix}.${key}` : key;
    if (typeof value === 'string') {
      result[path] = value;
    } else if (typeof value === 'object' && value !== null) {
      Object.assign(result, collectLeafEntries(value as Record<string, unknown>, path));
    }
  }
  return result;
}

function extractPlaceholders(value: string): string[] {
  return Array.from(value.matchAll(/\{\{\s*([a-zA-Z0-9_]+)\s*\}\}/g), (match) => match[1]).sort();
}

describe('AppComponent & T-025 Frontend Integration Wiring', () => {
  let httpMock: HttpTestingController;
  let router: Router;
  let authState: AuthStateService;
  let healthMonitor: HealthMonitorService;
  let loadingOverlay: LoadingOverlayService;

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
  });

  afterEach(() => {
    healthMonitor.stop();
    loadingOverlay.reset();
    httpMock.verify();
  });

  function flushShellInitRequests(): void {
    for (const req of httpMock.match('/api/config/public')) {
      req.flush(MOCK_PUBLIC_CONFIG_RESPONSE);
    }
    for (const req of httpMock.match('/api/health')) {
      req.flush(MOCK_HEALTH_RESPONSE);
    }
  }

  function initAsGuest(): void {
    authState.restoreSession().subscribe();
    httpMock
      .expectOne('/api/auth/me')
      .flush({ code: 'UNAUTHORIZED', message: 'Not signed in' }, { status: 401, statusText: 'Unauthorized' });
  }

  it('mounts OtAppShellComponent chrome (<ot-health-banner>, <ot-navbar>, <ot-loading-overlay>) and redirects guest / to /login', async () => {
    initAsGuest();
    const fixture = TestBed.createComponent(AppComponent);
    await router.navigateByUrl('/');
    fixture.detectChanges();
    flushShellInitRequests();
    fixture.detectChanges();

    expect(router.url).toBe('/login');
    const host = fixture.nativeElement as HTMLElement;
    expect(host.querySelector('ot-app-shell')).not.toBeNull();
    expect(host.querySelector('ot-health-banner')).not.toBeNull();
    expect(host.querySelector('ot-navbar')).not.toBeNull();
    expect(host.querySelector('ot-loading-overlay')).not.toBeNull();
    expect(host.querySelector('ot-login-page')).not.toBeNull();
  });

  it('blocks unauthenticated guests from /track-map, /my-tracks, and /admin and allows /privacy-and-terms-of-use, /404, and wildcard', async () => {
    initAsGuest();
    const fixture = TestBed.createComponent(AppComponent);

    for (const protectedPath of ['/track-map', '/my-tracks', '/admin']) {
      await router.navigateByUrl(protectedPath);
      fixture.detectChanges();
      expect(router.url).toBe('/login');
    }

    await router.navigateByUrl('/privacy-and-terms-of-use');
    fixture.detectChanges();
    expect(router.url).toBe('/privacy-and-terms-of-use');
    expect((fixture.nativeElement as HTMLElement).querySelector('ot-legal-page')).not.toBeNull();

    await router.navigateByUrl('/404');
    fixture.detectChanges();
    expect(router.url).toBe('/404');
    expect((fixture.nativeElement as HTMLElement).querySelector('ot-not-found-page')).not.toBeNull();

    await router.navigateByUrl('/unknown-route-xyz');
    fixture.detectChanges();
    expect(router.url).toBe('/unknown-route-xyz');
    expect((fixture.nativeElement as HTMLElement).querySelector('ot-not-found-page')).not.toBeNull();

    flushShellInitRequests();
  });

  it('redirects authenticated regular users from / and /login to /track-map, loads /my-tracks, and redirects /admin to /track-map (AC-12, AC-13, AC-51)', async () => {
    authState.applyAuthMeResponse(MOCK_AUTH_ME_RESPONSE);
    const fixture = TestBed.createComponent(AppComponent);

    await router.navigateByUrl('/');
    fixture.detectChanges();
    expect(router.url).toBe('/track-map');
    expect((fixture.nativeElement as HTMLElement).querySelector('[data-testid="track-map-page"]')).not.toBeNull();

    for (const req of httpMock.match('/api/me/entitlement')) {
      req.flush(MOCK_ENTITLEMENT_ALLOWED_RESPONSE);
    }
    flushShellInitRequests();

    await router.navigateByUrl('/login');
    fixture.detectChanges();
    expect(router.url).toBe('/track-map');

    await router.navigateByUrl('/admin');
    fixture.detectChanges();
    expect(router.url).toBe('/track-map');
    httpMock.expectNone('/api/admin/config');
    httpMock.expectNone('/api/admin/users');

    await router.navigateByUrl('/my-tracks');
    fixture.detectChanges();
    expect(router.url).toBe('/my-tracks');
    httpMock.expectOne('/api/me/uploads').flush(MOCK_MY_UPLOADS_RESPONSE);
    fixture.detectChanges();
    expect((fixture.nativeElement as HTMLElement).querySelector('[data-testid="my-tracks-page"]')).not.toBeNull();
  });

  it('allows system admin users into /admin, redirects to /admin/config, and mounts AdminShellComponent', async () => {
    authState.applyAuthMeResponse(ADMIN_ME_RESPONSE);
    const fixture = TestBed.createComponent(AppComponent);

    await router.navigateByUrl('/admin');
    fixture.detectChanges();

    expect(router.url).toBe('/admin/config');
    httpMock.expectOne('/api/admin/config').flush(MOCK_ADMIN_CONFIG_RESPONSE);
    flushShellInitRequests();
    fixture.detectChanges();

    const host = fixture.nativeElement as HTMLElement;
    expect(host.querySelector('[data-testid="admin-shell"]')).not.toBeNull();
    expect(host.querySelector('[data-testid="admin-config-page"]')).not.toBeNull();
  });

  it('maintains 100% he/en key and {{placeholder}} parity across all 5 i18n scopes (shared, auth, map, upload, admin)', () => {
    const scopes: readonly {
      readonly name: string;
      readonly he: Record<string, unknown>;
      readonly en: Record<string, unknown>;
    }[] = [
      { name: 'shared', he: heShared, en: enShared },
      { name: 'auth', he: heAuth, en: enAuth },
      { name: 'map', he: heMap, en: enMap },
      { name: 'upload', he: heUpload, en: enUpload },
      { name: 'admin', he: heAdmin, en: enAdmin },
    ];

    for (const scope of scopes) {
      const heEntries = collectLeafEntries(scope.he);
      const enEntries = collectLeafEntries(scope.en);

      expect(Object.keys(heEntries).length, `${scope.name} catalog non-empty`).toBeGreaterThan(0);
      expect(Object.keys(heEntries).sort(), `${scope.name} key parity`).toEqual(
        Object.keys(enEntries).sort(),
      );

      for (const [key, heValue] of Object.entries(heEntries)) {
        const enValue = enEntries[key];
        expect(heValue.trim().length, `${scope.name}.he.${key}`).toBeGreaterThan(0);
        expect(enValue.trim().length, `${scope.name}.en.${key}`).toBeGreaterThan(0);
        expect(extractPlaceholders(heValue), `${scope.name}.${key} placeholders`).toEqual(
          extractPlaceholders(enValue),
        );
      }
    }
  });
});
