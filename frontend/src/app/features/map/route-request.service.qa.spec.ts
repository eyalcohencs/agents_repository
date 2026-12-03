import { HttpHeaders, provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { throwError } from 'rxjs';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  OnTrackApiClient,
  type CoordinateSchema,
  type RouteCreateRequest,
  type RouteCreateResponse,
} from '../../api-client';
import { I18nService, LoadingOverlayService } from '../../core';
import { MOCK_ROUTE_CREATE_RESPONSE } from '../../shared/contracts';
import { registerMapI18nScope } from './map-i18n';
import { RouteRequestService, generateRouteRequestId } from './route-request.service';

const UUID_V4_REGEX = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

describe('QA: RouteRequestService (AC-23, AC-29, AC-49, AC-82, AC-88)', () => {
  let service: RouteRequestService;
  let httpMock: HttpTestingController;
  let loadingOverlay: LoadingOverlayService;
  let apiClient: OnTrackApiClient;

  const start: CoordinateSchema = { lat: 32.6123456789012, lng: 35.0187654321098, ele: 215.4 };
  const finish: CoordinateSchema = { lat: 32.6456789123456, lng: 35.0543219876543, ele: 342.8 };
  const altStart: CoordinateSchema = { lat: 32.6999991111111, lng: 35.0111112222222 };
  const altFinish: CoordinateSchema = { lat: 32.7123456789123, lng: 35.0876543210987 };

  beforeEach(() => {
    localStorage.clear();
    TestBed.configureTestingModule({
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    const i18n = TestBed.inject(I18nService);
    registerMapI18nScope(i18n);
    service = TestBed.inject(RouteRequestService);
    httpMock = TestBed.inject(HttpTestingController);
    loadingOverlay = TestBed.inject(LoadingOverlayService);
    apiClient = TestBed.inject(OnTrackApiClient);
  });

  afterEach(() => {
    httpMock.verify();
    loadingOverlay.reset();
    vi.restoreAllMocks();
  });

  describe('UUID v4 generation', () => {
    it('generates RFC 4122 UUID v4 strings across default, getRandomValues, and Math.random fallbacks', () => {
      const id1 = generateRouteRequestId();
      const id2 = generateRouteRequestId();
      expect(id1).toMatch(UUID_V4_REGEX);
      expect(id2).toMatch(UUID_V4_REGEX);
      expect(id1).not.toBe(id2);

      // Fallback 1: crypto.getRandomValues without randomUUID
      const origCrypto = globalThis.crypto;
      try {
        Object.defineProperty(globalThis, 'crypto', {
          configurable: true,
          value: {
            getRandomValues: (arr: Uint8Array) => {
              for (let i = 0; i < arr.length; i += 1) {
                arr[i] = (i * 17 + 9) & 0xff;
              }
              return arr;
            },
          },
        });
        expect(generateRouteRequestId()).toMatch(UUID_V4_REGEX);

        // Fallback 2: no globalThis.crypto at all
        Object.defineProperty(globalThis, 'crypto', {
          configurable: true,
          value: undefined,
        });
        expect(generateRouteRequestId()).toMatch(UUID_V4_REGEX);
      } finally {
        Object.defineProperty(globalThis, 'crypto', {
          configurable: true,
          value: origCrypto,
        });
      }
    });
  });

  describe('Payload shape, full precision, and LoadingOverlayService.track (AC-23, AC-49)', () => {
    it('sends exact payload shape with full coordinate precision and include_diagnostics: false', () => {
      const trackSpy = vi.spyOn(loadingOverlay, 'track');

      const obs$ = service.calculateRoute(start, finish);
      expect(trackSpy).toHaveBeenCalledOnce();
      expect(trackSpy.mock.calls[0][1]).toBe('map.page.loadingRoute');
      // Deferred overlay activates upon subscription
      expect(loadingOverlay.active()).toBe(false);

      obs$.subscribe();
      expect(loadingOverlay.active()).toBe(true);
      expect(loadingOverlay.messageKey()).toBe('map.page.loadingRoute');
      expect(service.inFlight()).toBe(true);

      const req = httpMock.expectOne('/api/routes');
      expect(req.request.method).toBe('POST');

      const body = req.request.body as RouteCreateRequest;
      expect(Object.keys(body).sort()).toEqual([
        'end_lat',
        'end_lng',
        'include_diagnostics',
        'request_id',
        'start_lat',
        'start_lng',
      ]);
      expect(body.request_id).toMatch(UUID_V4_REGEX);
      expect(body.start_lat).toBe(32.6123456789012);
      expect(body.start_lng).toBe(35.0187654321098);
      expect(body.end_lat).toBe(32.6456789123456);
      expect(body.end_lng).toBe(35.0543219876543);
      expect(body.include_diagnostics).toBe(false);

      req.flush({ ...MOCK_ROUTE_CREATE_RESPONSE, request_id: body.request_id });

      expect(loadingOverlay.active()).toBe(false);
      expect(service.inFlight()).toBe(false);
    });

    it('releases LoadingOverlayService and inFlight on error and on mid-flight unsubscribe', () => {
      // Error release
      service.calculateRoute(start, finish).subscribe({ error: () => undefined });
      expect(loadingOverlay.active()).toBe(true);
      const reqErr = httpMock.expectOne('/api/routes');
      reqErr.flush({ code: 'INTERNAL_ERROR', message: 'boom' }, { status: 500, statusText: 'Err' });
      expect(loadingOverlay.active()).toBe(false);
      expect(service.inFlight()).toBe(false);

      // Unsubscribe release
      const sub = service.calculateRoute(altStart, altFinish).subscribe();
      expect(loadingOverlay.active()).toBe(true);
      expect(service.inFlight()).toBe(true);
      const reqCancel = httpMock.expectOne('/api/routes');
      sub.unsubscribe();
      expect(reqCancel.cancelled).toBe(true);
      expect(loadingOverlay.active()).toBe(false);
      expect(service.inFlight()).toBe(false);
    });
  });

  describe('request_id reuse on ambiguous / in-flight failures (AC-82)', () => {
    it.each([
      { label: '500 Internal Server Error', status: 500, code: 'INTERNAL_ERROR' },
      { label: '502 Bad Gateway', status: 502, code: 'INTERNAL_ERROR' },
      { label: '503 Service Unavailable', status: 503, code: 'ROUTING_PROVIDER_ERROR' },
      { label: '504 Gateway Timeout', status: 504, code: 'SERVICE_UNAVAILABLE' },
      { label: '409 REQUEST_IN_FLIGHT', status: 409, code: 'REQUEST_IN_FLIGHT' },
    ])('reuses the exact same request_id after $label', ({ status, code }) => {
      service.calculateRoute(start, finish).subscribe({ error: () => undefined });
      const req1 = httpMock.expectOne('/api/routes');
      const id1 = (req1.request.body as RouteCreateRequest).request_id;
      expect(id1).toMatch(UUID_V4_REGEX);

      req1.flush({ code, message: 'transient' }, { status, statusText: 'Transient' });

      expect(loadingOverlay.active()).toBe(false);
      expect(service.hasRetryableRequest()).toBe(true);
      expect(service.retryableRequestId()).toBe(id1);
      expect(service.canRetryPendingRequest(start, finish)).toBe(true);
      expect(service.lastError()?.retryable).toBe(true);
      expect(service.lastError()?.expired).toBe(false);

      // Retry with same endpoints reuses identical request_id
      let recovered: RouteCreateResponse | null = null;
      service.calculateRoute(start, finish).subscribe((res) => {
        recovered = res;
      });
      const req2 = httpMock.expectOne('/api/routes');
      expect((req2.request.body as RouteCreateRequest).request_id).toBe(id1);
      req2.flush({ ...MOCK_ROUTE_CREATE_RESPONSE, request_id: id1, replayed: true });

      expect(recovered).not.toBeNull();
      expect(service.wasReplayed()).toBe(true);
      expect(service.retryableRequestId()).toBeNull();
      expect(service.hasRetryableRequest()).toBe(false);
    });

    it('reuses the exact same request_id across status 0, 503, and 409 REQUEST_IN_FLIGHT before recovering replayed route', () => {
      // Attempt 1: status 0 network drop (settled server-side, allowance now 0)
      service.calculateRoute(start, finish).subscribe({ error: () => undefined });
      const req1 = httpMock.expectOne('/api/routes');
      const logicalId = (req1.request.body as RouteCreateRequest).request_id;
      req1.error(new ProgressEvent('error'), { status: 0, statusText: 'Unknown Error' });

      expect(service.retryableRequestId()).toBe(logicalId);
      expect(service.lastError()?.retryable).toBe(true);

      // Attempt 2: 409 REQUEST_IN_FLIGHT (server still finishing original route)
      service.calculateRoute(start, finish).subscribe({ error: () => undefined });
      const req2 = httpMock.expectOne('/api/routes');
      expect((req2.request.body as RouteCreateRequest).request_id).toBe(logicalId);
      req2.flush(
        { code: 'REQUEST_IN_FLIGHT', message: 'Still running' },
        { status: 409, statusText: 'Conflict' },
      );

      expect(service.retryableRequestId()).toBe(logicalId);
      expect(service.lastError()?.retryable).toBe(true);
      expect(service.lastError()?.expired).toBe(false);

      // Dismissing error banner via clearError() must NOT wipe retryableRequestId
      service.clearError();
      expect(service.lastError()).toBeNull();
      expect(service.retryableRequestId()).toBe(logicalId);

      // Attempt 3: 503 transient failure
      service.calculateRoute(start, finish).subscribe({ error: () => undefined });
      const req3 = httpMock.expectOne('/api/routes');
      expect((req3.request.body as RouteCreateRequest).request_id).toBe(logicalId);
      req3.flush(
        { code: 'ROUTING_PROVIDER_ERROR', message: 'Upstream busy' },
        { status: 503, statusText: 'Service Unavailable' },
      );
      expect(service.retryableRequestId()).toBe(logicalId);

      // Attempt 4: 200 replayed: true recovered cleanly
      service.calculateRoute(start, finish).subscribe();
      const req4 = httpMock.expectOne('/api/routes');
      expect((req4.request.body as RouteCreateRequest).request_id).toBe(logicalId);
      req4.flush({ ...MOCK_ROUTE_CREATE_RESPONSE, request_id: logicalId, replayed: true });

      expect(service.wasReplayed()).toBe(true);
      expect(service.retryableRequestId()).toBeNull();
      expect(service.lastResponse()?.request_id).toBe(logicalId);
    });

    it('reuses the exact same request_id after client-side TimeoutError and AbortError and releases overlay', () => {
      const capturedIds: string[] = [];
      const timeoutErr = Object.assign(new Error('Request timed out'), { name: 'TimeoutError' });
      const abortErr = Object.assign(new Error('Request aborted'), { name: 'AbortError' });

      const createRouteSpy = vi
        .spyOn(apiClient, 'createRoute')
        .mockImplementationOnce((payload) => {
          capturedIds.push(payload.request_id);
          return throwError(() => timeoutErr);
        })
        .mockImplementationOnce((payload) => {
          capturedIds.push(payload.request_id);
          return throwError(() => abortErr);
        })
        .mockImplementationOnce((payload) => {
          capturedIds.push(payload.request_id);
          return throwError(() => timeoutErr);
        });

      service.calculateRoute(start, finish).subscribe({ error: () => undefined });
      expect(loadingOverlay.active()).toBe(false);
      expect(service.inFlight()).toBe(false);
      expect(service.lastError()?.retryable).toBe(true);
      expect(service.retryableRequestId()).toBe(capturedIds[0]);

      service.calculateRoute(start, finish).subscribe({ error: () => undefined });
      expect(capturedIds[1]).toBe(capturedIds[0]);
      expect(service.retryableRequestId()).toBe(capturedIds[0]);

      service.calculateRoute(start, finish).subscribe({ error: () => undefined });
      expect(capturedIds[2]).toBe(capturedIds[0]);
      expect(createRouteSpy).toHaveBeenCalledTimes(3);
    });

    it('preserves retryableRequestId when onEndpointsChanged receives identical lat/lng coordinates', () => {
      service.calculateRoute(start, finish).subscribe({ error: () => undefined });
      const req1 = httpMock.expectOne('/api/routes');
      const id1 = (req1.request.body as RouteCreateRequest).request_id;
      req1.error(new ProgressEvent('error'), { status: 0, statusText: 'Dropped' });

      // New object instances with identical lat/lng (even different ele)
      service.onEndpointsChanged(
        { lat: start.lat, lng: start.lng, ele: null },
        { lat: finish.lat, lng: finish.lng, ele: undefined },
      );

      expect(service.retryableRequestId()).toBe(id1);
      expect(service.canRetryPendingRequest(start, finish)).toBe(true);
    });
  });

  describe('Fresh UUID generation on terminal errors, success, and endpoint changes (AC-82, AC-29, AC-88)', () => {
    it.each([
      {
        label: '409 REQUEST_ID_EXPIRED',
        status: 409,
        code: 'REQUEST_ID_EXPIRED',
        expectedExpired: true,
        expectedI18nKey: 'shared.errors.REQUEST_ID_EXPIRED',
      },
      {
        label: '409 RESERVATION_EXPIRED',
        status: 409,
        code: 'RESERVATION_EXPIRED',
        expectedExpired: true,
        expectedI18nKey: 'shared.errors.RESERVATION_EXPIRED',
      },
      {
        label: '409 REQUEST_ID_CONFLICT',
        status: 409,
        code: 'REQUEST_ID_CONFLICT',
        expectedExpired: false,
        expectedI18nKey: 'shared.errors.REQUEST_ID_CONFLICT',
      },
      {
        label: '403 ROUTE_NOT_ALLOWED',
        status: 403,
        code: 'ROUTE_NOT_ALLOWED',
        expectedExpired: false,
        expectedI18nKey: 'shared.errors.ROUTE_NOT_ALLOWED',
      },
      {
        label: '429 RATE_LIMITED',
        status: 429,
        code: 'RATE_LIMITED',
        expectedExpired: false,
        expectedI18nKey: 'shared.errors.RATE_LIMITED_RETRY',
        headers: new HttpHeaders({ 'Retry-After': '30' }),
        expectedRetryAfter: 30,
      },
      {
        label: '429 ROUTING_PROVIDER_QUOTA',
        status: 429,
        code: 'ROUTING_PROVIDER_QUOTA',
        expectedExpired: false,
        expectedI18nKey: 'shared.errors.ROUTING_PROVIDER_QUOTA',
      },
      {
        label: '422 VALIDATION_ERROR',
        status: 422,
        code: 'VALIDATION_ERROR',
        expectedExpired: false,
        expectedI18nKey: 'shared.errors.VALIDATION_ERROR',
      },
      {
        label: '422 IDEMPOTENCY_KEY_MISMATCH',
        status: 422,
        code: 'IDEMPOTENCY_KEY_MISMATCH',
        expectedExpired: false,
        expectedI18nKey: 'shared.errors.IDEMPOTENCY_KEY_MISMATCH',
      },
    ])(
      'clears retryableRequestId and issues a fresh UUID v4 after $label',
      ({ status, code, expectedExpired, expectedI18nKey, headers, expectedRetryAfter }) => {
        service.calculateRoute(start, finish).subscribe({ error: () => undefined });
        const req1 = httpMock.expectOne('/api/routes');
        const id1 = (req1.request.body as RouteCreateRequest).request_id;

        req1.flush(
          { code, message: 'terminal' },
          { status, statusText: 'Terminal', headers },
        );

        expect(loadingOverlay.active()).toBe(false);
        expect(service.retryableRequestId()).toBeNull();
        expect(service.activeRequestId()).toBeNull();
        expect(service.hasRetryableRequest()).toBe(false);
        expect(service.canRetryPendingRequest(start, finish)).toBe(false);
        expect(service.lastError()?.status).toBe(status);
        expect(service.lastError()?.code).toBe(code);
        expect(service.lastError()?.i18nKey).toBe(expectedI18nKey);
        expect(service.lastError()?.retryable).toBe(false);
        expect(service.lastError()?.expired).toBe(expectedExpired);
        if (expectedRetryAfter !== undefined) {
          expect(service.lastError()?.retryAfterSeconds).toBe(expectedRetryAfter);
        }

        // Next call MUST generate a brand new UUID v4
        service.calculateRoute(start, finish).subscribe();
        const req2 = httpMock.expectOne('/api/routes');
        const id2 = (req2.request.body as RouteCreateRequest).request_id;
        expect(id2).toMatch(UUID_V4_REGEX);
        expect(id2).not.toBe(id1);
        req2.flush({ ...MOCK_ROUTE_CREATE_RESPONSE, request_id: id2 });
      },
    );

    it('generates a fresh UUID v4 after 200 success even for identical endpoints', () => {
      service.calculateRoute(start, finish).subscribe();
      const req1 = httpMock.expectOne('/api/routes');
      const id1 = (req1.request.body as RouteCreateRequest).request_id;
      req1.flush({ ...MOCK_ROUTE_CREATE_RESPONSE, request_id: id1, replayed: false });

      expect(service.activeRequestId()).toBeNull();
      expect(service.retryableRequestId()).toBeNull();
      expect(service.wasReplayed()).toBe(false);

      service.calculateRoute(start, finish).subscribe();
      const req2 = httpMock.expectOne('/api/routes');
      const id2 = (req2.request.body as RouteCreateRequest).request_id;
      expect(id2).toMatch(UUID_V4_REGEX);
      expect(id2).not.toBe(id1);
      req2.flush({ ...MOCK_ROUTE_CREATE_RESPONSE, request_id: id2, replayed: false });
    });

    it('generates a fresh UUID v4 when start or finish changes directly or via onEndpointsChanged / reset', () => {
      // Seed a retryable request for (start, finish)
      service.calculateRoute(start, finish).subscribe({ error: () => undefined });
      const req1 = httpMock.expectOne('/api/routes');
      const id1 = (req1.request.body as RouteCreateRequest).request_id;
      req1.flush({ code: 'INTERNAL_ERROR', message: 'fail' }, { status: 500, statusText: 'Err' });
      expect(service.canRetryPendingRequest(start, finish)).toBe(true);
      expect(service.canRetryPendingRequest(altStart, finish)).toBe(false);
      expect(service.canRetryPendingRequest(start, altFinish)).toBe(false);
      expect(service.canRetryPendingRequest(null, finish)).toBe(false);

      // Calling calculateRoute directly with changed start MUST NOT reuse id1
      service.calculateRoute(altStart, finish).subscribe({ error: () => undefined });
      const req2 = httpMock.expectOne('/api/routes');
      const id2 = (req2.request.body as RouteCreateRequest).request_id;
      expect(id2).toMatch(UUID_V4_REGEX);
      expect(id2).not.toBe(id1);
      req2.flush({ code: 'INTERNAL_ERROR', message: 'fail 2' }, { status: 502, statusText: 'Err' });

      // Changing finish via onEndpointsChanged clears retryableRequestId
      service.onEndpointsChanged(altStart, altFinish);
      expect(service.retryableRequestId()).toBeNull();
      service.calculateRoute(altStart, altFinish).subscribe({ error: () => undefined });
      const req3 = httpMock.expectOne('/api/routes');
      const id3 = (req3.request.body as RouteCreateRequest).request_id;
      expect(id3).toMatch(UUID_V4_REGEX);
      expect(id3).not.toBe(id2);
      req3.flush({ code: 'INTERNAL_ERROR', message: 'fail 3' }, { status: 503, statusText: 'Err' });

      // reset() (Clear All) clears retryable state so same endpoints get fresh UUID
      service.reset();
      expect(service.retryableRequestId()).toBeNull();
      expect(service.lastError()).toBeNull();
      expect(service.lastResponse()).toBeNull();
      expect(service.wasReplayed()).toBe(false);

      service.calculateRoute(altStart, altFinish).subscribe();
      const req4 = httpMock.expectOne('/api/routes');
      const id4 = (req4.request.body as RouteCreateRequest).request_id;
      expect(id4).toMatch(UUID_V4_REGEX);
      expect(id4).not.toBe(id3);
      req4.flush({ ...MOCK_ROUTE_CREATE_RESPONSE, request_id: id4 });
    });
  });
});
