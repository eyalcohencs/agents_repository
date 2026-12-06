import { DestroyRef, Injectable, InjectionToken, NgZone, computed, inject, signal } from '@angular/core';
import { Observable, Subscription, catchError, interval, map, of, switchMap } from 'rxjs';
import { OnTrackApiClient } from '../../api-client';
import type { HealthBannerState } from '../../shared/contracts';
import { AuthStateService } from '../auth/auth-state.service';

export const HEALTH_POLL_INTERVAL_MS = 60_000;
export const DEFAULT_SUPPORT_EMAIL = 'support@ontrack.local';

const SAFE_EMAIL_PATTERN = /^[^\s@<>?&"'\\,;]+@[^\s@<>?&"'\\,;]+\.[^\s@<>?&"'\\,;]+$/;

export function sanitizeSupportEmail(raw: string | null | undefined): string {
  if (typeof raw !== 'string') {
    return DEFAULT_SUPPORT_EMAIL;
  }
  const trimmed = raw.trim();
  if (!trimmed || trimmed.length > 254) {
    return DEFAULT_SUPPORT_EMAIL;
  }
  for (let i = 0; i < trimmed.length; i++) {
    const code = trimmed.charCodeAt(i);
    if (code <= 0x1f || code === 0x7f) {
      return DEFAULT_SUPPORT_EMAIL;
    }
  }
  if (!SAFE_EMAIL_PATTERN.test(trimmed)) {
    return DEFAULT_SUPPORT_EMAIL;
  }
  return trimmed;
}

export const OT_HEALTH_POLL_INTERVAL_MS = new InjectionToken<number>(
  'OT_HEALTH_POLL_INTERVAL_MS',
  {
    providedIn: 'root',
    factory: () => HEALTH_POLL_INTERVAL_MS,
  },
);

@Injectable({ providedIn: 'root' })
export class HealthMonitorService {
  private readonly api = inject(OnTrackApiClient);
  private readonly authState = inject(AuthStateService);
  private readonly pollIntervalMs = inject(OT_HEALTH_POLL_INTERVAL_MS);
  private readonly ngZone = inject(NgZone);
  private readonly destroyRef = inject(DestroyRef);

  private readonly stateSignal = signal<HealthBannerState>({
    healthy: true,
    lastCheckedAt: null,
    degradedSince: null,
  });
  private readonly supportEmailSignal = signal<string>(DEFAULT_SUPPORT_EMAIL);

  private initialCheckSubscription: Subscription | null = null;
  private pollSubscription: Subscription | null = null;
  private publicConfigLoaded = false;

  readonly state = this.stateSignal.asReadonly();
  readonly isHealthy = computed(() => this.stateSignal().healthy);
  readonly supportEmail = this.supportEmailSignal.asReadonly();
  readonly supportMailtoHref = computed(() => `mailto:${sanitizeSupportEmail(this.supportEmailSignal())}`);

  constructor() {
    this.destroyRef.onDestroy(() => {
      this.stop();
    });
  }

  start(): void {
    if (!this.publicConfigLoaded) {
      this.publicConfigLoaded = true;
      this.api
        .getPublicConfig()
        .pipe(catchError(() => of(null)))
        .subscribe((config) => {
          if (config) {
            this.supportEmailSignal.set(sanitizeSupportEmail(config.support_email));
          }
        });
    }

    if (this.pollSubscription && !this.pollSubscription.closed) {
      return;
    }

    this.initialCheckSubscription?.unsubscribe();
    this.initialCheckSubscription = this.checkHealthNow().subscribe();

    this.ngZone.runOutsideAngular(() => {
      this.pollSubscription = interval(this.pollIntervalMs)
        .pipe(switchMap(() => this.ngZone.run(() => this.checkHealthNow())))
        .subscribe();
    });
  }

  stop(): void {
    if (this.initialCheckSubscription) {
      this.initialCheckSubscription.unsubscribe();
      this.initialCheckSubscription = null;
    }
    if (this.pollSubscription) {
      this.pollSubscription.unsubscribe();
      this.pollSubscription = null;
    }
  }

  checkHealthNow(): Observable<boolean> {
    return this.api.getHealth().pipe(
      map((response) => {
        const ok = response.status === 'ok' && response.database === 'ok';
        const now = new Date().toISOString();
        const wasUnhealthy = !this.stateSignal().healthy;

        if (ok) {
          this.stateSignal.set({
            healthy: true,
            lastCheckedAt: now,
            degradedSince: null,
          });
          if (wasUnhealthy || this.authState.logoutPending() !== null) {
            this.authState.retryPendingLogout().subscribe();
          }
          return true;
        }

        this.markUnhealthy(now);
        return false;
      }),
      catchError(() => {
        this.markUnhealthy(new Date().toISOString());
        return of(false);
      }),
    );
  }

  private markUnhealthy(now: string): void {
    const existingDegradedSince = this.stateSignal().degradedSince;
    this.stateSignal.set({
      healthy: false,
      lastCheckedAt: now,
      degradedSince: existingDegradedSince ?? now,
    });
  }
}
