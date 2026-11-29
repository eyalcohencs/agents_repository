import { HttpClient, HttpHeaders } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { Router, provideRouter } from '@angular/router';
import { firstValueFrom } from 'rxjs';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MOCK_LOGIN_RESPONSE } from '../../shared/contracts';
import { AuthStateService } from '../auth';
import { I18nService } from '../i18n';
import { provideOnTrackCore } from '../providers';
import { ApiErrorService } from './index';

describe('Core HTTP Interceptors & ApiErrorService', () => {
  let http: HttpClient;
  let httpMock: HttpTestingController;
  let authState: AuthStateService;
  let apiErrors: ApiErrorService;
  let i18n: I18nService;
  let router: Router;

  beforeEach(() => {
    localStorage.clear();
    TestBed.configureTestingModule({
      providers: [provideOnTrackCore(), provideHttpClientTesting(), provideRouter([])],
    });

    http = TestBed.inject(HttpClient);
    httpMock = TestBed.inject(HttpTestingController);
    authState = TestBed.inject(AuthStateService);
    apiErrors = TestBed.inject(ApiErrorService);
    i18n = TestBed.inject(I18nService);
    router = TestBed.inject(Router);
  });

  afterEach(() => {
    httpMock.verify();
    localStorage.clear();
  });

  it('attaches X-Requested-With: XMLHttpRequest on unsafe methods only', () => {
    http.get('/api/health').subscribe();
    const getReq = httpMock.expectOne('/api/health');
    expect(getReq.request.headers.has('X-Requested-With')).toBe(false);
    getReq.flush({ status: 'ok', database: 'ok' });

    for (const [method, call$] of [
      ['POST', http.post('/api/routes', {})],
      ['PUT', http.put('/api/admin/config', {})],
      ['PATCH', http.patch('/api/me/preferences', { preferred_language: 'en' })],
      ['DELETE', http.delete('/api/uploads/123')],
    ] as const) {
      call$.subscribe();
      const req = httpMock.expectOne(() => true);
      expect(req.request.method).toBe(method);
      expect(req.request.headers.getAll('X-Requested-With')).toEqual(['XMLHttpRequest']);
      req.flush({});
    }
  });

  it('clears auth state and navigates to /login on 401 from protected /api/* routes, but excludes /api/auth/{login,register,logout,me}', async () => {
    const navSpy = vi.spyOn(router, 'navigate').mockResolvedValue(true);
    authState.applyLoginResponse(MOCK_LOGIN_RESPONSE);

    for (const excludedUrl of [
      '/api/auth/login',
      '/api/auth/register',
      '/api/auth/logout',
      '/api/auth/me',
    ]) {
      const reqPromise = firstValueFrom(http.get(excludedUrl)).catch((err: unknown) => err);
      httpMock
        .expectOne(excludedUrl)
        .flush({ code: 'UNAUTHORIZED', message: 'nope' }, { status: 401, statusText: 'Unauthorized' });
      await reqPromise;
      expect(authState.isAuthenticated()).toBe(true);
      expect(navSpy).not.toHaveBeenCalled();
    }

    const protectedPromise = firstValueFrom(http.get('/api/me/uploads')).catch((err: unknown) => err);
    httpMock
      .expectOne('/api/me/uploads')
      .flush({ code: 'SESSION_EXPIRED', message: 'expired' }, { status: 401, statusText: 'Unauthorized' });
    const err = await protectedPromise;

    expect(authState.isAuthenticated()).toBe(false);
    expect(navSpy).toHaveBeenCalledWith(['/login']);
    expect(apiErrors.getNormalizedError(err).code).toBe('SESSION_EXPIRED');
  });

  it('maps ErrorResponse codes to localized messages and handles 429 Retry-After header & details.retry_after_seconds', async () => {
    i18n.setLanguage('en', { syncServer: false, broadcast: false });

    // 403 domain code
    const routePromise = firstValueFrom(http.post('/api/routes', {})).catch((err: unknown) => err);
    httpMock.expectOne('/api/routes').flush(
      { code: 'ROUTE_NOT_ALLOWED', message: 'locked' },
      { status: 403, statusText: 'Forbidden' },
    );
    const routeErr = apiErrors.getNormalizedError(await routePromise);
    expect(routeErr.code).toBe('ROUTE_NOT_ALLOWED');
    expect(routeErr.i18nKey).toBe('shared.errors.ROUTE_NOT_ALLOWED');
    expect(routeErr.message).toContain('Route planning is currently locked');

    // 429 with Retry-After header
    const rateHeaderPromise = firstValueFrom(http.get('/api/map/search?q=haifa')).catch(
      (err: unknown) => err,
    );
    httpMock.expectOne('/api/map/search?q=haifa').flush(
      { code: 'RATE_LIMITED', message: 'slow down' },
      {
        status: 429,
        statusText: 'Too Many Requests',
        headers: new HttpHeaders({ 'Retry-After': '45' }),
      },
    );
    const rateHeaderErr = apiErrors.getNormalizedError(await rateHeaderPromise);
    expect(rateHeaderErr.code).toBe('RATE_LIMITED');
    expect(rateHeaderErr.retryAfterSeconds).toBe(45);
    expect(rateHeaderErr.message).toContain('45');

    // 429 with details.retry_after_seconds in Hebrew
    i18n.setLanguage('he', { syncServer: false, broadcast: false });
    const rateDetailPromise = firstValueFrom(http.get('/api/map/search?q=חיפה')).catch(
      (err: unknown) => err,
    );
    httpMock.expectOne('/api/map/search?q=חיפה').flush(
      { code: 'RATE_LIMITED', message: 'slow down', details: { retry_after_seconds: 12 } },
      { status: 429, statusText: 'Too Many Requests' },
    );
    const rateDetailErr = apiErrors.getNormalizedError(await rateDetailPromise);
    expect(rateDetailErr.retryAfterSeconds).toBe(12);
    expect(rateDetailErr.message).toContain('12');
    expect(rateDetailErr.message).toContain('שניות');
  });

  it('QA edge cases: handles non-API 401, excluded auth URL with query string, plain-text Nginx 429, GEOCODING_PROVIDER_QUOTA 429, and unknown error fallback', async () => {
    const navSpy = vi.spyOn(router, 'navigate').mockResolvedValue(true);
    authState.applyLoginResponse(MOCK_LOGIN_RESPONSE);
    i18n.setLanguage('en', { syncServer: false, broadcast: false });

    // Non-/api/* 401 (e.g. external tile host) must NOT clear auth state or redirect.
    const tilePromise = firstValueFrom(
      http.get('https://tiles.example.org/Hebrew/Tiles/13/1/2.png'),
    ).catch((err: unknown) => err);
    httpMock
      .expectOne('https://tiles.example.org/Hebrew/Tiles/13/1/2.png')
      .flush('denied', { status: 401, statusText: 'Unauthorized' });
    await tilePromise;
    expect(authState.isAuthenticated()).toBe(true);
    expect(navSpy).not.toHaveBeenCalled();

    // Excluded auth route with query string must NOT redirect.
    const loginQueryPromise = firstValueFrom(http.get('/api/auth/login?next=/track-map')).catch(
      (err: unknown) => err,
    );
    httpMock
      .expectOne('/api/auth/login?next=/track-map')
      .flush({ code: 'INVALID_CREDENTIALS', message: 'bad' }, { status: 401, statusText: 'Unauthorized' });
    await loginQueryPromise;
    expect(authState.isAuthenticated()).toBe(true);
    expect(navSpy).not.toHaveBeenCalled();

    // Plain-text Nginx 429 with Retry-After header -> RATE_LIMITED + localized seconds.
    const nginx429Promise = firstValueFrom(http.get('/api/routes')).catch((err: unknown) => err);
    httpMock.expectOne('/api/routes').flush('Too Many Requests', {
      status: 429,
      statusText: 'Too Many Requests',
      headers: new HttpHeaders({ 'Retry-After': '18' }),
    });
    const nginxErr = apiErrors.getNormalizedError(await nginx429Promise);
    expect(nginxErr.code).toBe('RATE_LIMITED');
    expect(nginxErr.retryAfterSeconds).toBe(18);
    expect(nginxErr.message).toContain('18');

    // 429 GEOCODING_PROVIDER_QUOTA keeps its specific i18n key.
    const geoQuotaPromise = firstValueFrom(http.get('/api/map/search?q=haifa')).catch(
      (err: unknown) => err,
    );
    httpMock.expectOne('/api/map/search?q=haifa').flush(
      { code: 'GEOCODING_PROVIDER_QUOTA', message: 'quota' },
      { status: 429, statusText: 'Too Many Requests' },
    );
    const geoErr = apiErrors.getNormalizedError(await geoQuotaPromise);
    expect(geoErr.code).toBe('GEOCODING_PROVIDER_QUOTA');
    expect(geoErr.i18nKey).toBe('shared.errors.GEOCODING_PROVIDER_QUOTA');

    // Unknown backend error code safely falls back to shared.errors.INTERNAL_ERROR.
    const unknownPromise = firstValueFrom(http.get('/api/me/entitlement')).catch(
      (err: unknown) => err,
    );
    httpMock.expectOne('/api/me/entitlement').flush(
      { code: 'SOME_FUTURE_UNKNOWN_CODE', message: 'raw internal detail' },
      { status: 500, statusText: 'Server Error' },
    );
    const unknownErr = apiErrors.getNormalizedError(await unknownPromise);
    expect(unknownErr.message).not.toContain('SOME_FUTURE_UNKNOWN_CODE');
    expect(unknownErr.message).toContain('unexpected server error');
  });

  it('restricts CSRF header and 401 session clearing strictly to same-origin /api/* requests (excluding cross-origin and protocol-relative URLs)', async () => {
    const navSpy = vi.spyOn(router, 'navigate').mockResolvedValue(true);
    authState.applyLoginResponse(MOCK_LOGIN_RESPONSE);

    // Cross-origin POST to /api/* must NOT receive X-Requested-With
    http.post('https://evil.example.com/api/routes', {}).subscribe();
    const crossPost = httpMock.expectOne('https://evil.example.com/api/routes');
    expect(crossPost.request.headers.has('X-Requested-With')).toBe(false);
    crossPost.flush({});

    // Protocol-relative POST must NOT receive X-Requested-With
    http.post('//evil.example.com/api/routes', {}).subscribe();
    const protoRelPost = httpMock.expectOne('//evil.example.com/api/routes');
    expect(protoRelPost.request.headers.has('X-Requested-With')).toBe(false);
    protoRelPost.flush({});

    // Same-origin non-/api/ POST must NOT receive X-Requested-With
    http.post('/other/endpoint', {}).subscribe();
    const nonApiPost = httpMock.expectOne('/other/endpoint');
    expect(nonApiPost.request.headers.has('X-Requested-With')).toBe(false);
    nonApiPost.flush({});

    // Same-origin absolute /api/* POST DOES receive X-Requested-With
    const sameOriginUrl = `${window.location.origin}/api/routes`;
    http.post(sameOriginUrl, {}).subscribe();
    const sameOriginPost = httpMock.expectOne(sameOriginUrl);
    expect(sameOriginPost.request.headers.get('X-Requested-With')).toBe('XMLHttpRequest');
    sameOriginPost.flush({});

    // Cross-origin 401 on /api/* must NOT clear OnTrack session or navigate to /login
    const cross401Promise = firstValueFrom(
      http.get('https://evil.example.com/api/me/uploads'),
    ).catch((err: unknown) => err);
    httpMock
      .expectOne('https://evil.example.com/api/me/uploads')
      .flush({ code: 'UNAUTHORIZED', message: 'nope' }, { status: 401, statusText: 'Unauthorized' });
    await cross401Promise;
    expect(authState.isAuthenticated()).toBe(true);
    expect(navSpy).not.toHaveBeenCalled();

    // Protocol-relative 401 must NOT clear OnTrack session or navigate to /login
    const protoRel401Promise = firstValueFrom(
      http.get('//evil.example.com/api/me/uploads'),
    ).catch((err: unknown) => err);
    httpMock
      .expectOne('//evil.example.com/api/me/uploads')
      .flush({ code: 'UNAUTHORIZED', message: 'nope' }, { status: 401, statusText: 'Unauthorized' });
    await protoRel401Promise;
    expect(authState.isAuthenticated()).toBe(true);
    expect(navSpy).not.toHaveBeenCalled();
  });
});
