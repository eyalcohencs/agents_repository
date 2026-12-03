import { Injectable, computed, inject, signal } from '@angular/core';
import { Observable, catchError, finalize, tap, throwError } from 'rxjs';
import {
  OnTrackApiClient,
  type CoordinateSchema,
  type RouteCreateRequest,
  type RouteCreateResponse,
} from '../../api-client';
import { ApiErrorService, I18nService, LoadingOverlayService } from '../../core';

const FALLBACK_ERROR_I18N_KEY = 'shared.errors.INTERNAL_ERROR';

export interface RouteEndpoints {
  readonly start: CoordinateSchema;
  readonly finish: CoordinateSchema;
}

export interface RouteRequestError {
  readonly status: number;
  readonly code: string;
  readonly i18nKey: string;
  readonly message: string;
  readonly retryAfterSeconds: number | null;
  readonly retryable: boolean;
  readonly expired: boolean;
}

export function generateRouteRequestId(): string {
  const cryptoApi = globalThis.crypto;
  if (cryptoApi && typeof cryptoApi.randomUUID === 'function') {
    return cryptoApi.randomUUID();
  }
  const bytes = new Uint8Array(16);
  if (cryptoApi && typeof cryptoApi.getRandomValues === 'function') {
    cryptoApi.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function sameCoordinate(a: CoordinateSchema | null, b: CoordinateSchema | null): boolean {
  if (a === null || b === null) {
    return a === b;
  }
  return a.lat === b.lat && a.lng === b.lng;
}

function sameEndpoints(a: RouteEndpoints | null, start: CoordinateSchema | null, finish: CoordinateSchema | null): boolean {
  if (a === null || start === null || finish === null) {
    return false;
  }
  return sameCoordinate(a.start, start) && sameCoordinate(a.finish, finish);
}

function isTimeoutError(error: unknown): boolean {
  return error instanceof Error && (error.name === 'TimeoutError' || error.name === 'AbortError');
}

function isAmbiguousFailure(error: unknown, status: number): boolean {
  return status === 0 || status >= 500 || isTimeoutError(error);
}

/**
 * Manages the logical `request_id` (UUID) lifecycle for `/api/routes` (AC-82, AC-29, AC-88):
 * - Generates one UUID per logical `(start, finish)` calculation.
 * - Preserves and reuses the same `request_id` when retrying after an ambiguous
 *   network/timeout/5xx error (`status === 0 || status >= 500`) even if remaining
 *   free allowance reads `0` (`replayed: true`).
 * - Generates a fresh `request_id` on Start/Finish changes, `Clear All`, after `200`
 *   success, or after `409 REQUEST_ID_EXPIRED`.
 * - Wraps `createRoute` with `LoadingOverlayService.track()` (AC-23, AC-49).
 */
@Injectable({ providedIn: 'root' })
export class RouteRequestService {
  private readonly api = inject(OnTrackApiClient);
  private readonly apiError = inject(ApiErrorService);
  private readonly i18n = inject(I18nService);
  private readonly loadingOverlay = inject(LoadingOverlayService);

  private readonly activeRequestIdSignal = signal<string | null>(null);
  private readonly retryableRequestIdSignal = signal<string | null>(null);
  private readonly boundEndpointsSignal = signal<RouteEndpoints | null>(null);
  private readonly inFlightSignal = signal<boolean>(false);
  private readonly lastErrorSignal = signal<RouteRequestError | null>(null);
  private readonly lastResponseSignal = signal<RouteCreateResponse | null>(null);
  private readonly wasReplayedSignal = signal<boolean>(false);

  readonly activeRequestId = this.activeRequestIdSignal.asReadonly();
  readonly retryableRequestId = this.retryableRequestIdSignal.asReadonly();
  readonly inFlight = this.inFlightSignal.asReadonly();
  readonly lastError = this.lastErrorSignal.asReadonly();
  readonly lastResponse = this.lastResponseSignal.asReadonly();
  readonly wasReplayed = this.wasReplayedSignal.asReadonly();
  readonly hasRetryableRequest = computed(() => this.retryableRequestIdSignal() !== null);

  onEndpointsChanged(start: CoordinateSchema | null, finish: CoordinateSchema | null): void {
    const bound = this.boundEndpointsSignal();
    if (bound && sameEndpoints(bound, start, finish)) {
      return;
    }
    this.activeRequestIdSignal.set(null);
    this.retryableRequestIdSignal.set(null);
    this.boundEndpointsSignal.set(null);
    this.lastErrorSignal.set(null);
    this.wasReplayedSignal.set(false);
  }

  canRetryPendingRequest(
    start: CoordinateSchema | null,
    finish: CoordinateSchema | null,
  ): boolean {
    if (this.retryableRequestIdSignal() === null) {
      return false;
    }
    return sameEndpoints(this.boundEndpointsSignal(), start, finish);
  }

  clearError(): void {
    this.lastErrorSignal.set(null);
  }

  reset(): void {
    this.activeRequestIdSignal.set(null);
    this.retryableRequestIdSignal.set(null);
    this.boundEndpointsSignal.set(null);
    this.lastErrorSignal.set(null);
    this.lastResponseSignal.set(null);
    this.wasReplayedSignal.set(false);
  }

  calculateRoute(
    start: CoordinateSchema,
    finish: CoordinateSchema,
  ): Observable<RouteCreateResponse> {
    const reuseExisting = this.canRetryPendingRequest(start, finish);
    const requestId =
      reuseExisting && this.retryableRequestIdSignal()
        ? this.retryableRequestIdSignal()!
        : generateRouteRequestId();

    this.activeRequestIdSignal.set(requestId);
    this.boundEndpointsSignal.set({
      start: { lat: start.lat, lng: start.lng, ele: start.ele },
      finish: { lat: finish.lat, lng: finish.lng, ele: finish.ele },
    });
    this.lastErrorSignal.set(null);
    this.wasReplayedSignal.set(false);
    this.inFlightSignal.set(true);

    const payload: RouteCreateRequest = {
      request_id: requestId,
      start_lat: start.lat,
      start_lng: start.lng,
      end_lat: finish.lat,
      end_lng: finish.lng,
      include_diagnostics: false,
    };

    return this.loadingOverlay.track(this.api.createRoute(payload), 'map.page.loadingRoute').pipe(
      tap((response) => {
        this.lastResponseSignal.set(response);
        this.wasReplayedSignal.set(Boolean(response.replayed));
        this.lastErrorSignal.set(null);
        // After 200 success, clear active/retryable request_id so the next calculation creates a fresh UUID.
        this.activeRequestIdSignal.set(null);
        this.retryableRequestIdSignal.set(null);
        this.boundEndpointsSignal.set(null);
      }),
      catchError((error: unknown) => {
        const normalized = this.apiError.getNormalizedError(error);
        const ambiguous = isAmbiguousFailure(error, normalized.status);
        const inFlightConflict =
          normalized.status === 409 && normalized.code === 'REQUEST_IN_FLIGHT';
        const expired =
          normalized.status === 409 &&
          (normalized.code === 'REQUEST_ID_EXPIRED' || normalized.code === 'RESERVATION_EXPIRED');
        const retryable = ambiguous || inFlightConflict;

        if (retryable) {
          this.retryableRequestIdSignal.set(requestId);
        } else {
          this.activeRequestIdSignal.set(null);
          this.retryableRequestIdSignal.set(null);
          this.boundEndpointsSignal.set(null);
        }

        const safeI18nKey = this.i18n.hasKey(normalized.i18nKey)
          ? normalized.i18nKey
          : FALLBACK_ERROR_I18N_KEY;
        const routeError: RouteRequestError = {
          status: normalized.status,
          code: normalized.code,
          i18nKey: safeI18nKey,
          message: normalized.message,
          retryAfterSeconds: normalized.retryAfterSeconds,
          retryable,
          expired,
        };
        this.lastErrorSignal.set(routeError);
        return throwError(() => error);
      }),
      finalize(() => {
        this.inFlightSignal.set(false);
      }),
    );
  }
}
