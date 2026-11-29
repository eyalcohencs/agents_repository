import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import {
  ActivatedRouteSnapshot,
  Router,
  RouterStateSnapshot,
  UrlTree,
  provideRouter,
} from '@angular/router';
import { firstValueFrom, isObservable } from 'rxjs';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  AUTH_BROADCAST_CHANNEL,
  LOGOUT_PENDING_STORAGE_KEY,
  MOCK_AUTH_ME_RESPONSE,
  MOCK_LOGIN_REQUEST,
  MOCK_LOGIN_RESPONSE,
  MOCK_LOGOUT_RESPONSE,
  type AuthBroadcastEvent,
} from '../../shared/contracts';
import { I18nService } from '../i18n';
import { AuthStateService, adminGuard, authGuard, guestGuard } from './index';

class FakeBroadcastChannel {
  static instances: FakeBroadcastChannel[] = [];
  onmessage: ((event: MessageEvent<unknown>) => void) | null = null;
  closed = false;

  constructor(readonly name: string) {
    FakeBroadcastChannel.instances.push(this);
  }

  postMessage(data: unknown): void {
    for (const peer of FakeBroadcastChannel.instances) {
      if (peer !== this && peer.name === this.name && !peer.closed && peer.onmessage) {
        peer.onmessage(new MessageEvent('message', { data }));
      }
    }
  }

  close(): void {
    this.closed = true;
  }
}

describe('AuthStateService & Route Guards (AC-11, AC-14, AC-15, AC-111)', () => {
  let auth: AuthStateService;
  let i18n: I18nService;
  let httpMock: HttpTestingController;
  let router: Router;
  const originalBroadcastChannel = window.BroadcastChannel;

  beforeEach(() => {
    localStorage.clear();
    FakeBroadcastChannel.instances = [];
    Object.defineProperty(window, 'BroadcastChannel', {
      configurable: true,
      writable: true,
      value: FakeBroadcastChannel,
    });

    TestBed.configureTestingModule({
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });

    auth = TestBed.inject(AuthStateService);
    i18n = TestBed.inject(I18nService);
    httpMock = TestBed.inject(HttpTestingController);
    router = TestBed.inject(Router);
  });

  afterEach(() => {
    httpMock.verify();
    localStorage.clear();
    Object.defineProperty(window, 'BroadcastChannel', {
      configurable: true,
      writable: true,
      value: originalBroadcastChannel,
    });
  });

  it('logs in, stores session & contribution level, syncs preferred_language without extra PATCH, and patches preferences when user toggles language', async () => {
    const loginPromise = firstValueFrom(auth.login(MOCK_LOGIN_REQUEST));
    const loginReq = httpMock.expectOne('/api/auth/login');
    expect(loginReq.request.method).toBe('POST');
    loginReq.flush({ ...MOCK_LOGIN_RESPONSE, preferred_language: 'en' });

    await loginPromise;
    expect(auth.isAuthenticated()).toBe(true);
    expect(auth.sessionId()).toBe(MOCK_LOGIN_RESPONSE.session_id);
    expect(auth.contributionLevel()?.badge_key).toBe('adventurer');
    expect(i18n.language()).toBe('en');

    // User switches language while authenticated -> triggers PATCH /api/me/preferences
    i18n.setLanguage('he');
    const prefReq = httpMock.expectOne('/api/me/preferences');
    expect(prefReq.request.method).toBe('PATCH');
    expect(prefReq.request.body).toEqual({ preferred_language: 'he' });
    prefReq.flush({ preferred_language: 'he' });
  });

  it('AC-11(a)(b): persists logout_pending on logout failure, blocks restoreSession, and revokes on recovery', async () => {
    const navSpy = vi.spyOn(router, 'navigate').mockResolvedValue(true);
    auth.applyLoginResponse(MOCK_LOGIN_RESPONSE);

    const logoutPromise = firstValueFrom(auth.logout());
    const logoutReq = httpMock.expectOne('/api/auth/logout');
    expect(logoutReq.request.body).toEqual({
      expected_session_id: MOCK_LOGIN_RESPONSE.session_id,
    });
    logoutReq.flush({ code: 'INTERNAL_ERROR', message: 'db down' }, { status: 500, statusText: 'Error' });

    const confirmed = await logoutPromise;
    expect(confirmed).toBe(false);
    expect(auth.isAuthenticated()).toBe(false);
    expect(auth.localLogoutNotice()).toBe(true);
    expect(auth.logoutPending()?.sessionId).toBe(MOCK_LOGIN_RESPONSE.session_id);
    expect(localStorage.getItem(LOGOUT_PENDING_STORAGE_KEY)).toBeTruthy();
    expect(navSpy).toHaveBeenCalledWith(['/login']);

    // Refresh while backend is down -> restoreSession MUST NOT call /api/auth/me
    const restored = await firstValueFrom(auth.restoreSession());
    expect(restored).toBeNull();
    httpMock.expectNone('/api/auth/me');
    expect(auth.isAuthenticated()).toBe(false);

    // Backend recovers -> retryPendingLogout sends expected_session_id and clears pending record
    const retryPromise = firstValueFrom(auth.retryPendingLogout());
    const retryReq = httpMock.expectOne('/api/auth/logout');
    expect(retryReq.request.body).toEqual({
      expected_session_id: MOCK_LOGIN_RESPONSE.session_id,
    });
    retryReq.flush(MOCK_LOGOUT_RESPONSE);

    const retried = await retryPromise;
    expect(retried).toBe(true);
    expect(auth.logoutPending()).toBeNull();
    expect(auth.localLogoutNotice()).toBe(false);
    expect(localStorage.getItem(LOGOUT_PENDING_STORAGE_KEY)).toBeNull();
  });

  it('AC-11(c): clears stale logout_pending when another tab broadcasts LOGIN and handles superseded retry safely', async () => {
    vi.spyOn(router, 'navigate').mockResolvedValue(true);
    auth.applyLoginResponse(MOCK_LOGIN_RESPONSE);
    const logoutPromise = firstValueFrom(auth.logout());
    httpMock
      .expectOne('/api/auth/logout')
      .flush({ code: 'SERVICE_UNAVAILABLE', message: 'down' }, { status: 503, statusText: 'Down' });
    await logoutPromise;

    expect(auth.logoutPending()?.sessionId).toBe(MOCK_LOGIN_RESPONSE.session_id);

    // Simulate Tab B broadcasting fresh LOGIN with a new session_id
    const peerChannel = new FakeBroadcastChannel(AUTH_BROADCAST_CHANNEL);
    const loginEvent: AuthBroadcastEvent = { type: 'LOGIN', sessionId: 'sess_new_tab_b' };
    peerChannel.postMessage(loginEvent);

    expect(auth.logoutPending()).toBeNull();
    expect(auth.localLogoutNotice()).toBe(false);
    expect(localStorage.getItem(LOGOUT_PENDING_STORAGE_KEY)).toBeNull();

    // Also test direct superseded 200 response if retry already fired
    localStorage.setItem(
      LOGOUT_PENDING_STORAGE_KEY,
      JSON.stringify({
        sessionId: 'sess_old_tab_a',
        failedAt: new Date().toISOString(),
        attempts: 1,
      }),
    );
    const retryPromise = firstValueFrom(auth.retryPendingLogout());
    const req = httpMock.expectOne('/api/auth/logout');
    expect(req.request.body).toEqual({ expected_session_id: 'sess_old_tab_a' });
    req.flush({ revoked: false, reason: 'superseded' });

    expect(await retryPromise).toBe(true);
    expect(localStorage.getItem(LOGOUT_PENDING_STORAGE_KEY)).toBeNull();
    peerChannel.close();
  });

  it('synchronizes LOGOUT and LANGUAGE_CHANGED across tabs via BroadcastChannel and storage fallback', () => {
    const navSpy = vi.spyOn(router, 'navigate').mockResolvedValue(true);
    auth.applyLoginResponse(MOCK_LOGIN_RESPONSE);

    const peerChannel = new FakeBroadcastChannel(AUTH_BROADCAST_CHANNEL);
    peerChannel.postMessage({ type: 'LANGUAGE_CHANGED', language: 'en' } satisfies AuthBroadcastEvent);
    expect(i18n.language()).toBe('en');

    peerChannel.postMessage({ type: 'LOGOUT', sessionId: MOCK_LOGIN_RESPONSE.session_id } satisfies AuthBroadcastEvent);
    expect(auth.isAuthenticated()).toBe(false);
    expect(navSpy).toHaveBeenCalledWith(['/login']);
    peerChannel.close();

    // Verify storage event fallback
    window.dispatchEvent(
      new StorageEvent('storage', {
        key: `${AUTH_BROADCAST_CHANNEL}.event`,
        newValue: JSON.stringify({
          sender: 'other-tab',
          timestamp: Date.now(),
          payload: { type: 'LANGUAGE_CHANGED', language: 'he' },
        }),
      }),
    );
    expect(i18n.language()).toBe('he');
  });

  it('enforces authGuard, guestGuard, and adminGuard properly', async () => {
    const dummyRoute = {} as ActivatedRouteSnapshot;
    const dummyState = {} as RouterStateSnapshot;

    // Unauthenticated -> authGuard attempts restoreSession -> redirects to /login
    const authRes = TestBed.runInInjectionContext(() => authGuard(dummyRoute, dummyState));
    const authPromise = isObservable(authRes) ? firstValueFrom(authRes) : Promise.resolve(authRes);
    httpMock.expectOne('/api/auth/me').flush({}, { status: 401, statusText: 'Unauthorized' });
    const authGuardResult = await authPromise;
    expect(authGuardResult).toBeInstanceOf(UrlTree);
    expect((authGuardResult as UrlTree).toString()).toBe('/login');

    // Unauthenticated -> guestGuard allows
    const guestRes = TestBed.runInInjectionContext(() => guestGuard(dummyRoute, dummyState));
    expect(guestRes).toBe(true);

    // Regular user -> authGuard allows, guestGuard redirects to /track-map, adminGuard redirects to /track-map
    auth.applyAuthMeResponse({ ...MOCK_AUTH_ME_RESPONSE, user_type: 'regular' });
    expect(TestBed.runInInjectionContext(() => authGuard(dummyRoute, dummyState))).toBe(true);
    const guestRedirect = TestBed.runInInjectionContext(() => guestGuard(dummyRoute, dummyState));
    expect((guestRedirect as UrlTree).toString()).toBe('/track-map');
    const adminDenied = TestBed.runInInjectionContext(() => adminGuard(dummyRoute, dummyState));
    expect((adminDenied as UrlTree).toString()).toBe('/track-map');

    // System admin -> adminGuard allows
    auth.applyAuthMeResponse({ ...MOCK_AUTH_ME_RESPONSE, user_type: 'system' });
    expect(TestBed.runInInjectionContext(() => adminGuard(dummyRoute, dummyState))).toBe(true);
  });

  it('QA edge cases: guest language switch avoids PATCH, 401 logout avoids logout_pending, and failed retry increments attempts without duplicate in-flight calls', async () => {
    const navSpy = vi.spyOn(router, 'navigate').mockResolvedValue(true);

    // 1. Guest toggles language -> persists locally, ZERO PATCH /api/me/preferences calls.
    i18n.setLanguage('en');
    httpMock.expectNone('/api/me/preferences');
    expect(i18n.language()).toBe('en');

    // 2. Logout receiving 401 (already revoked/expired) cleans up cleanly without logout_pending.
    auth.applyLoginResponse(MOCK_LOGIN_RESPONSE);
    const expiredLogoutPromise = firstValueFrom(auth.logout());
    httpMock
      .expectOne('/api/auth/logout')
      .flush({ code: 'SESSION_EXPIRED', message: 'expired' }, { status: 401, statusText: 'Unauthorized' });
    expect(await expiredLogoutPromise).toBe(true);
    expect(auth.logoutPending()).toBeNull();
    expect(auth.localLogoutNotice()).toBe(false);
    expect(localStorage.getItem(LOGOUT_PENDING_STORAGE_KEY)).toBeNull();
    expect(navSpy).toHaveBeenCalledWith(['/login']);

    // 3. Failed retryPendingLogout increments attempts and blocks concurrent duplicate retries.
    localStorage.setItem(
      LOGOUT_PENDING_STORAGE_KEY,
      JSON.stringify({
        sessionId: 'sess_retry_edge',
        failedAt: '2026-01-01T00:00:00Z',
        attempts: 1,
      }),
    );

    const firstRetryPromise = firstValueFrom(auth.retryPendingLogout());
    // Concurrent duplicate call while first is in flight returns false immediately without a 2nd HTTP call.
    const dupRetryResult = await firstValueFrom(auth.retryPendingLogout());
    expect(dupRetryResult).toBe(false);

    const retryReq = httpMock.expectOne('/api/auth/logout');
    retryReq.flush({ code: 'SERVICE_UNAVAILABLE', message: 'still down' }, { status: 503, statusText: 'Down' });
    expect(await firstRetryPromise).toBe(false);
    expect(auth.logoutPending()?.attempts).toBe(2);
  });

  it('discards stale in-flight restoreSession() response if local logout, cross-tab LOGOUT, or logout_pending occurs while /api/auth/me is pending', async () => {
    vi.spyOn(router, 'navigate').mockResolvedValue(true);

    // Case 1: cross-tab LOGOUT arrives while /api/auth/me is in flight
    const restorePromise1 = firstValueFrom(auth.restoreSession());
    const meReq1 = httpMock.expectOne('/api/auth/me');

    const peerChannel = new FakeBroadcastChannel(AUTH_BROADCAST_CHANNEL);
    peerChannel.postMessage({ type: 'LOGOUT', sessionId: MOCK_AUTH_ME_RESPONSE.session_id } satisfies AuthBroadcastEvent);

    meReq1.flush(MOCK_AUTH_ME_RESPONSE);
    expect(await restorePromise1).toBeNull();
    expect(auth.isAuthenticated()).toBe(false);
    expect(auth.sessionId()).toBeNull();
    peerChannel.close();

    // Case 2: logout_pending is written to localStorage while /api/auth/me is in flight
    const restorePromise2 = firstValueFrom(auth.restoreSession());
    const meReq2 = httpMock.expectOne('/api/auth/me');

    localStorage.setItem(
      LOGOUT_PENDING_STORAGE_KEY,
      JSON.stringify({
        sessionId: MOCK_AUTH_ME_RESPONSE.session_id,
        failedAt: new Date().toISOString(),
        attempts: 1,
      }),
    );

    meReq2.flush(MOCK_AUTH_ME_RESPONSE);
    expect(await restorePromise2).toBeNull();
    expect(auth.isAuthenticated()).toBe(false);
    expect(auth.localLogoutNotice()).toBe(true);
    expect(auth.logoutPending()?.sessionId).toBe(MOCK_AUTH_ME_RESPONSE.session_id);
  });
});
