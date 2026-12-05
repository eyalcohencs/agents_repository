import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { Router, provideRouter } from '@angular/router';
import { RouterTestingHarness } from '@angular/router/testing';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { MOCK_ADMIN_CONFIG_RESPONSE, MOCK_ADMIN_USERS_RESPONSE } from '../../shared/contracts';
import { ADMIN_ROUTES } from './admin.routes';

describe('AdminShellComponent & ADMIN_ROUTES (AC-38, AC-109)', () => {
  let httpMock: HttpTestingController;
  let router: Router;

  beforeEach(() => {
    localStorage.clear();
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        provideRouter([{ path: 'admin', children: ADMIN_ROUTES }]),
      ],
    });
    httpMock = TestBed.inject(HttpTestingController);
    router = TestBed.inject(Router);
  });

  afterEach(() => {
    httpMock.verify();
  });

  it('redirects /admin to /admin/config by default and renders all 5 admin nav tabs', async () => {
    const harness = await RouterTestingHarness.create();
    await harness.navigateByUrl('/admin');

    httpMock.expectOne('/api/admin/config').flush(MOCK_ADMIN_CONFIG_RESPONSE);
    harness.detectChanges();

    expect(router.url).toBe('/admin/config');
    const el = harness.routeNativeElement as HTMLElement;
    expect(el.querySelector('[data-testid="admin-tab-config"]')).not.toBeNull();
    expect(el.querySelector('[data-testid="admin-tab-map"]')).not.toBeNull();
    expect(el.querySelector('[data-testid="admin-tab-users"]')).not.toBeNull();
    expect(el.querySelector('[data-testid="admin-tab-imports"]')).not.toBeNull();
    expect(el.querySelector('[data-testid="admin-tab-playground"]')).not.toBeNull();
    expect(el.querySelector('[data-testid="admin-config-page"]')).not.toBeNull();
  });

  it('navigates across map, users, imports, and playground views inside the same SPA', async () => {
    const harness = await RouterTestingHarness.create();

    await harness.navigateByUrl('/admin/map');
    harness.detectChanges();
    expect((harness.routeNativeElement as HTMLElement).querySelector('[data-testid="admin-repository-map-page"]')).not.toBeNull();

    await harness.navigateByUrl('/admin/users');
    httpMock.expectOne('/api/admin/users').flush(MOCK_ADMIN_USERS_RESPONSE);
    harness.detectChanges();
    expect((harness.routeNativeElement as HTMLElement).querySelector('[data-testid="admin-users-page"]')).not.toBeNull();

    await harness.navigateByUrl('/admin/imports');
    harness.detectChanges();
    expect((harness.routeNativeElement as HTMLElement).querySelector('[data-testid="admin-imports-page"]')).not.toBeNull();

    await harness.navigateByUrl('/admin/playground');
    harness.detectChanges();
    expect((harness.routeNativeElement as HTMLElement).querySelector('[data-testid="admin-playground-page"]')).not.toBeNull();
  });
});
