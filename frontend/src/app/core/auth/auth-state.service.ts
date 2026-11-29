import { DOCUMENT } from '@angular/common';
import { HttpErrorResponse } from '@angular/common/http';
import { DestroyRef, Injectable, computed, inject, signal } from '@angular/core';
import { Router } from '@angular/router';
import { Observable, catchError, finalize, map, of, tap } from 'rxjs';
import {
  OnTrackApiClient,
  type AuthMeResponse,
  type AuthenticatedUserSchema,
  type ContributionLevelInfo,
  type LoginRequest,
  type LoginResponse,
} from '../../api-client';
import {
  AUTH_BROADCAST_CHANNEL,
  LANGUAGE_STORAGE_KEY,
  LOGOUT_PENDING_STORAGE_KEY,
  type AuthBroadcastEvent,
  type LogoutPendingRecord,
  type SupportedLanguage,
} from '../../shared/contracts';
import { I18nService } from '../i18n';

const AUTH_STORAGE_EVENT_KEY = `${AUTH_BROADCAST_CHANNEL}.event`;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

function parseLogoutPendingRecord(raw: string | null): LogoutPendingRecord | null {
  if (!raw) {
    return null;
  }
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!isRecord(parsed)) {
      return null;
    }
    const sessionId =
      typeof parsed['sessionId'] === 'string' || parsed['sessionId'] === null
        ? (parsed['sessionId'] as string | null)
        : null;
    const failedAt =
      typeof parsed['failedAt'] === 'string' ? parsed['failedAt'] : new Date().toISOString();
    const attempts =
      typeof parsed['attempts'] === 'number' && Number.isFinite(parsed['attempts'])
        ? parsed['attempts']
        : 1;
    return { sessionId, failedAt, attempts };
  } catch {
    return null;
  }
}

function parseBroadcastEvent(value: unknown): AuthBroadcastEvent | null {
  if (!isRecord(value)) {
    return null;
  }
  const type = value['type'];
  if (type === 'LOGIN' && typeof value['sessionId'] === 'string') {
    return { type: 'LOGIN', sessionId: value['sessionId'] };
  }
  if (
    type === 'LOGOUT' &&
    (typeof value['sessionId'] === 'string' || value['sessionId'] === null)
  ) {
    return { type: 'LOGOUT', sessionId: value['sessionId'] as string | null };
  }
  if (
    type === 'LANGUAGE_CHANGED' &&
    (value['language'] === 'he' || value['language'] === 'en')
  ) {
    return { type: 'LANGUAGE_CHANGED', language: value['language'] };
  }
  return null;
}

@Injectable({ providedIn: 'root' })
export class AuthStateService {
  private readonly api = inject(OnTrackApiClient);
  private readonly i18n = inject(I18nService);
  private readonly router = inject(Router);
  private readonly document = inject(DOCUMENT);
  private readonly destroyRef = inject(DestroyRef);

  private readonly userSignal = signal<AuthenticatedUserSchema | null>(null);
  private readonly sessionIdSignal = signal<string | null>(null);
  private readonly contributionLevelSignal = signal<ContributionLevelInfo | null>(null);
  private readonly logoutPendingSignal = signal<LogoutPendingRecord | null>(
    this.readLogoutPendingFromStorage(),
  );
  private readonly localLogoutNoticeSignal = signal<boolean>(this.logoutPendingSignal() !== null);
  private readonly initializedSignal = signal<boolean>(false);

  private channel: BroadcastChannel | null = null;
  private retryInFlight = false;
  private authEpoch = 0;
  private readonly instanceId = `${Date.now()}-${Math.random().toString(36).slice(2)}`;

  readonly user = this.userSignal.asReadonly();
  readonly sessionId = this.sessionIdSignal.asReadonly();
  readonly contributionLevel = this.contributionLevelSignal.asReadonly();
  readonly logoutPending = this.logoutPendingSignal.asReadonly();
  readonly localLogoutNotice = this.localLogoutNoticeSignal.asReadonly();
  readonly initialized = this.initializedSignal.asReadonly();
  readonly isAuthenticated = computed(() => this.userSignal() !== null);
  readonly isAdmin = computed(() => this.userSignal()?.user_type === 'system');

  constructor() {
    this.setupLanguageSync();
    this.setupCrossTabSync();

    this.destroyRef.onDestroy(() => {
      this.i18n.setLanguageSyncHandler(null);
      if (this.channel) {
        this.channel.close();
        this.channel = null;
      }
      const win = this.document?.defaultView;
      if (win) {
        win.removeEventListener('storage', this.handleStorageEvent);
      }
    });
  }

  login(credentials: LoginRequest): Observable<LoginResponse> {
    return this.api.authLogin(credentials).pipe(
      tap((response) => {
        this.applyLoginResponse(response);
      }),
    );
  }

  applyLoginResponse(response: LoginResponse): void {
    this.authEpoch += 1;
    this.clearLogoutPendingState();
    this.userSignal.set(response.user);
    this.sessionIdSignal.set(response.session_id);
    this.contributionLevelSignal.set(response.contribution_level);
    this.initializedSignal.set(true);

    const preferredLanguage = response.preferred_language ?? response.user.preferred_language;
    if (preferredLanguage) {
      this.i18n.setLanguage(preferredLanguage, { syncServer: false, broadcast: false });
    }

    this.broadcast({ type: 'LOGIN', sessionId: response.session_id });
  }

  applyAuthMeResponse(response: AuthMeResponse): void {
    this.userSignal.set({
      id: response.id,
      username: response.username,
      email: response.email,
      first_name: response.first_name,
      last_name: response.last_name,
      user_type: response.user_type,
      preferred_language: response.preferred_language,
    });
    this.sessionIdSignal.set(response.session_id);
    this.contributionLevelSignal.set(response.contribution_level);
    this.initializedSignal.set(true);

    if (response.preferred_language) {
      this.i18n.setLanguage(response.preferred_language, { syncServer: false, broadcast: false });
    }
  }

  restoreSession(): Observable<AuthMeResponse | null> {
    const pending = this.readLogoutPendingFromStorage();
    this.logoutPendingSignal.set(pending);
    if (pending !== null) {
      this.localLogoutNoticeSignal.set(true);
      this.clearLocalStateOnly();
      this.initializedSignal.set(true);
      return of(null);
    }

    const requestEpoch = this.authEpoch;

    return this.api.authMe().pipe(
      map((response) => {
        const latestPending = this.readLogoutPendingFromStorage();
        if (latestPending !== null || this.authEpoch !== requestEpoch) {
          if (latestPending !== null) {
            this.logoutPendingSignal.set(latestPending);
            this.localLogoutNoticeSignal.set(true);
            this.clearLocalStateOnly();
          }
          this.initializedSignal.set(true);
          return null;
        }
        this.applyAuthMeResponse(response);
        return response;
      }),
      catchError(() => {
        if (this.authEpoch === requestEpoch) {
          this.clearLocalStateOnly();
        }
        this.initializedSignal.set(true);
        return of(null);
      }),
    );
  }

  logout(): Observable<boolean> {
    this.authEpoch += 1;
    const expectedSessionId = this.sessionIdSignal();
    const body = expectedSessionId ? { expected_session_id: expectedSessionId } : {};

    return this.api.authLogout(body).pipe(
      map(() => {
        this.authEpoch += 1;
        this.clearLogoutPendingState();
        this.clearLocalStateOnly();
        this.broadcast({ type: 'LOGOUT', sessionId: expectedSessionId });
        void this.router.navigate(['/login']);
        return true;
      }),
      catchError((error: unknown) => {
        this.authEpoch += 1;
        if (error instanceof HttpErrorResponse && error.status === 401) {
          this.clearLogoutPendingState();
          this.clearLocalStateOnly();
          this.broadcast({ type: 'LOGOUT', sessionId: expectedSessionId });
          void this.router.navigate(['/login']);
          return of(true);
        }

        const pendingRecord: LogoutPendingRecord = {
          sessionId: expectedSessionId,
          failedAt: new Date().toISOString(),
          attempts: 1,
        };
        this.writeLogoutPendingToStorage(pendingRecord);
        this.logoutPendingSignal.set(pendingRecord);
        this.localLogoutNoticeSignal.set(true);
        this.clearLocalStateOnly();
        this.broadcast({ type: 'LOGOUT', sessionId: expectedSessionId });
        void this.router.navigate(['/login']);
        return of(false);
      }),
    );
  }

  retryPendingLogout(): Observable<boolean> {
    const pending = this.readLogoutPendingFromStorage();
    this.logoutPendingSignal.set(pending);

    if (pending === null || this.retryInFlight) {
      return of(false);
    }

    this.retryInFlight = true;
    const body = pending.sessionId ? { expected_session_id: pending.sessionId } : {};

    return this.api.authLogout(body).pipe(
      map(() => {
        this.clearLogoutPendingIfMatches(pending.sessionId);
        return true;
      }),
      catchError((error: unknown) => {
        if (error instanceof HttpErrorResponse && error.status === 401) {
          this.clearLogoutPendingIfMatches(pending.sessionId);
          return of(true);
        }

        const current = this.readLogoutPendingFromStorage();
        if (current && current.sessionId === pending.sessionId) {
          const updated: LogoutPendingRecord = {
            sessionId: current.sessionId,
            failedAt: current.failedAt,
            attempts: current.attempts + 1,
          };
          this.writeLogoutPendingToStorage(updated);
          this.logoutPendingSignal.set(updated);
        }
        return of(false);
      }),
      finalize(() => {
        this.retryInFlight = false;
      }),
    );
  }

  clearLocalSession(options?: { readonly navigateToLogin?: boolean }): void {
    this.authEpoch += 1;
    this.clearLocalStateOnly();
    if (options?.navigateToLogin) {
      void this.router.navigate(['/login']);
    }
  }

  dismissLocalLogoutNotice(): void {
    this.localLogoutNoticeSignal.set(false);
  }

  updateContributionLevel(level: ContributionLevelInfo): void {
    this.contributionLevelSignal.set(level);
  }

  private setupLanguageSync(): void {
    this.i18n.setLanguageSyncHandler((language, { syncServer, broadcast }) => {
      if (syncServer && this.isAuthenticated()) {
        this.api
          .patchMyPreferences({ preferred_language: language })
          .pipe(catchError(() => of(null)))
          .subscribe();
      }
      if (broadcast) {
        this.broadcast({ type: 'LANGUAGE_CHANGED', language });
      }
    });
  }

  private setupCrossTabSync(): void {
    const win = this.document?.defaultView;
    if (!win) {
      return;
    }

    if (typeof win.BroadcastChannel === 'function') {
      try {
        this.channel = new win.BroadcastChannel(AUTH_BROADCAST_CHANNEL);
        this.channel.onmessage = (message: MessageEvent<unknown>) => {
          const event = parseBroadcastEvent(message.data);
          if (event) {
            this.handleCrossTabEvent(event);
          }
        };
      } catch {
        this.channel = null;
      }
    }

    win.addEventListener('storage', this.handleStorageEvent);
  }

  private readonly handleStorageEvent = (event: StorageEvent): void => {
    if (event.key === AUTH_STORAGE_EVENT_KEY && event.newValue) {
      try {
        const parsed: unknown = JSON.parse(event.newValue);
        if (isRecord(parsed) && parsed['sender'] === this.instanceId) {
          return;
        }
        const broadcastEvent = isRecord(parsed) ? parseBroadcastEvent(parsed['payload']) : null;
        if (broadcastEvent) {
          this.handleCrossTabEvent(broadcastEvent);
        }
      } catch {
        // Ignore malformed storage events.
      }
      return;
    }

    if (event.key === LOGOUT_PENDING_STORAGE_KEY) {
      const pending = parseLogoutPendingRecord(event.newValue);
      this.logoutPendingSignal.set(pending);
      if (pending !== null) {
        this.authEpoch += 1;
        this.localLogoutNoticeSignal.set(true);
        this.clearLocalStateOnly();
      } else {
        this.localLogoutNoticeSignal.set(false);
      }
      return;
    }

    if (event.key === LANGUAGE_STORAGE_KEY && (event.newValue === 'he' || event.newValue === 'en')) {
      this.i18n.setLanguage(event.newValue as SupportedLanguage, {
        syncServer: false,
        broadcast: false,
        persistStorage: false,
      });
    }
  };

  private handleCrossTabEvent(event: AuthBroadcastEvent): void {
    switch (event.type) {
      case 'LOGIN': {
        this.authEpoch += 1;
        this.clearLogoutPendingState();
        break;
      }
      case 'LOGOUT': {
        this.authEpoch += 1;
        const pending = this.readLogoutPendingFromStorage();
        this.logoutPendingSignal.set(pending);
        this.localLogoutNoticeSignal.set(pending !== null);
        this.clearLocalStateOnly();
        void this.router.navigate(['/login']);
        break;
      }
      case 'LANGUAGE_CHANGED': {
        this.i18n.setLanguage(event.language, {
          syncServer: false,
          broadcast: false,
          persistStorage: false,
        });
        break;
      }
    }
  }

  private broadcast(event: AuthBroadcastEvent): void {
    if (this.channel) {
      try {
        this.channel.postMessage(event);
      } catch {
        // Ignore closed channel errors.
      }
    }

    try {
      const storage = this.document?.defaultView?.localStorage;
      if (storage) {
        storage.setItem(
          AUTH_STORAGE_EVENT_KEY,
          JSON.stringify({
            sender: this.instanceId,
            timestamp: Date.now(),
            payload: event,
          }),
        );
      }
    } catch {
      // Ignore restricted storage.
    }
  }

  private clearLocalStateOnly(): void {
    this.userSignal.set(null);
    this.sessionIdSignal.set(null);
    this.contributionLevelSignal.set(null);
  }

  private clearLogoutPendingState(): void {
    this.logoutPendingSignal.set(null);
    this.localLogoutNoticeSignal.set(false);
    this.removeLogoutPendingFromStorage();
  }

  private clearLogoutPendingIfMatches(sessionId: string | null): void {
    const latest = this.readLogoutPendingFromStorage();
    if (latest === null || latest.sessionId === sessionId) {
      this.clearLogoutPendingState();
    }
  }

  private readLogoutPendingFromStorage(): LogoutPendingRecord | null {
    try {
      const raw = this.document?.defaultView?.localStorage?.getItem(LOGOUT_PENDING_STORAGE_KEY);
      return parseLogoutPendingRecord(raw ?? null);
    } catch {
      return null;
    }
  }

  private writeLogoutPendingToStorage(record: LogoutPendingRecord): void {
    try {
      this.document?.defaultView?.localStorage?.setItem(
        LOGOUT_PENDING_STORAGE_KEY,
        JSON.stringify(record),
      );
    } catch {
      // Ignore restricted storage.
    }
  }

  private removeLogoutPendingFromStorage(): void {
    try {
      this.document?.defaultView?.localStorage?.removeItem(LOGOUT_PENDING_STORAGE_KEY);
    } catch {
      // Ignore restricted storage.
    }
  }
}
