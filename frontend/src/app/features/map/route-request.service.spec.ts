import { HttpErrorResponse, HttpHeaders, provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import type { CoordinateSchema, RouteCreateResponse } from '../../api-client';
import { I18nService, LoadingOverlayService } from '../../core';
import { MOCK_ROUTE_CREATE_RESPONSE } from '../../shared/contracts';
import { registerMapI18nScope } from './map-i18n';
import { RouteRequestService } from './route-request.service';

describe('RouteRequestService (AC-23, AC-29, AC-49, AC-82, AC-88)', () => {
  let service: RouteRequestService;
  let httpMock: HttpTestingController;
  let loadingOverlay: LoadingOverlayService;

  const start: CoordinateSchema = { lat: 32.612345, lng: 35.018765 };
  const finish: CoordinateSchema = { lat: 32.645678, lng: 35.054321 };
  const newFinish: CoordinateSchema = { lat: 32.701111, lng: 35.099999 };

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
  });

  afterEach(() => {
    httpMock.verify();
    loadingOverlay.reset();
  });

  it('tracks LoadingOverlayService during calculateRoute, sends full precision, and generates fresh UUID after 200 success', () => {
    let firstResponse: RouteCreateResponse | null = null;
    service.calculateRoute(start, finish).subscribe((res) => {
      firstResponse = res;
    });

    expect(loadingOverlay.active()).toBe(true);
    expect(service.inFlight()).toBe(true);

    const req1 = httpMock.expectOne('/api/routes');
    expect(req1.request.method).toBe('POST');
    expect(req1.request.body.start_lat).toBe(32.612345);
    expect(req1.request.body.start_lng).toBe(35.018765);
    expect(req1.request.body.end_lat).toBe(32.645678);
    expect(req1.request.body.end_lng).toBe(35.054321);
    const firstId = req1.request.body.request_id as string;
    expect(firstId).toMatch(/^[0-9a-f-]{36}$/i);

    req1.flush({ ...MOCK_ROUTE_CREATE_RESPONSE, request_id: firstId });

    expect(firstResponse).not.toBeNull();
    expect(loadingOverlay.active()).toBe(false);
    expect(service.inFlight()).toBe(false);
    expect(service.retryableRequestId()).toBeNull();

    // Next calculation for the same endpoints generates a fresh UUID
    service.calculateRoute(start, finish).subscribe();
    const req2 = httpMock.expectOne('/api/routes');
    const secondId = req2.request.body.request_id as string;
    expect(secondId).not.toBe(firstId);
    req2.flush({ ...MOCK_ROUTE_CREATE_RESPONSE, request_id: secondId });
  });

  it('reuses the exact same request_id after status 0 / 5xx network drop and recovers replayed route (AC-82)', () => {
    let failed = false;
    service.calculateRoute(start, finish).subscribe({
      error: () => {
        failed = true;
      },
    });

    const req1 = httpMock.expectOne('/api/routes');
    const logicalId = req1.request.body.request_id as string;
    // Simulate dropped connection (status 0)
    req1.error(new ProgressEvent('error'), { status: 0, statusText: 'Unknown Error' });

    expect(failed).toBe(true);
    expect(loadingOverlay.active()).toBe(false);
    expect(service.canRetryPendingRequest(start, finish)).toBe(true);
    expect(service.retryableRequestId()).toBe(logicalId);
    expect(service.lastError()?.retryable).toBe(true);

    // Retry reuses the identical request_id and recovers replayed: true
    let recovered: RouteCreateResponse | null = null;
    service.calculateRoute(start, finish).subscribe((res) => {
      recovered = res;
    });

    const req2 = httpMock.expectOne('/api/routes');
    expect(req2.request.body.request_id).toBe(logicalId);
    req2.flush({ ...MOCK_ROUTE_CREATE_RESPONSE, request_id: logicalId, replayed: true });

    expect(recovered).not.toBeNull();
    expect(service.wasReplayed()).toBe(true);
    expect(service.retryableRequestId()).toBeNull();
  });

  it('generates a fresh request_id when Start/Finish changes, on reset(), or after 409 REQUEST_ID_EXPIRED (AC-82)', () => {
    service.calculateRoute(start, finish).subscribe({ error: () => undefined });
    const req1 = httpMock.expectOne('/api/routes');
    const id1 = req1.request.body.request_id as string;
    req1.flush(
      { code: 'INTERNAL_ERROR', message: 'gateway drop' },
      { status: 502, statusText: 'Bad Gateway' },
    );
    expect(service.canRetryPendingRequest(start, finish)).toBe(true);

    // Retrying gets 409 REQUEST_ID_EXPIRED -> clears retryableRequestId so next call gets fresh UUID
    service.calculateRoute(start, finish).subscribe({ error: () => undefined });
    const req2 = httpMock.expectOne('/api/routes');
    expect(req2.request.body.request_id).toBe(id1);
    req2.flush(
      { code: 'REQUEST_ID_EXPIRED', message: 'Expired' },
      { status: 409, statusText: 'Conflict' },
    );

    expect(service.lastError()?.expired).toBe(true);
    expect(service.lastError()?.code).toBe('REQUEST_ID_EXPIRED');
    expect(service.canRetryPendingRequest(start, finish)).toBe(false);

    // Next attempt gets a fresh UUID
    service.calculateRoute(start, finish).subscribe({ error: () => undefined });
    const req3 = httpMock.expectOne('/api/routes');
    const id3 = req3.request.body.request_id as string;
    expect(id3).not.toBe(id1);
    req3.flush({ code: 'INTERNAL_ERROR', message: 'drop again' }, { status: 504, statusText: 'Timeout' });
    expect(service.canRetryPendingRequest(start, finish)).toBe(true);

    // Changing endpoints resets retryableRequestId -> fresh UUID
    service.onEndpointsChanged(start, newFinish);
    expect(service.canRetryPendingRequest(start, newFinish)).toBe(false);

    service.calculateRoute(start, newFinish).subscribe({ error: () => undefined });
    const req4 = httpMock.expectOne('/api/routes');
    expect(req4.request.body.request_id).not.toBe(id3);
    req4.flush({ code: 'INTERNAL_ERROR', message: 'drop 3' }, { status: 500, statusText: 'Error' });

    // Clear All reset() clears retryableRequestId
    service.reset();
    expect(service.retryableRequestId()).toBeNull();
    expect(service.lastError()).toBeNull();
  });

  it('surfaces localized 429 Retry-After, 403 ROUTE_NOT_ALLOWED, and 503 provider failure errors (AC-29, AC-88)', () => {
    // 429 with Retry-After
    service.calculateRoute(start, finish).subscribe({ error: () => undefined });
    const req429 = httpMock.expectOne('/api/routes');
    req429.flush(
      { code: 'RATE_LIMITED', message: 'Slow down' },
      {
        status: 429,
        statusText: 'Too Many Requests',
        headers: new HttpHeaders({ 'Retry-After': '45' }),
      },
    );
    expect(service.lastError()?.status).toBe(429);
    expect(service.lastError()?.i18nKey).toBe('shared.errors.RATE_LIMITED_RETRY');
    expect(service.lastError()?.retryAfterSeconds).toBe(45);
    expect(service.lastError()?.retryable).toBe(false);

    // 403 ROUTE_NOT_ALLOWED
    service.calculateRoute(start, finish).subscribe({ error: () => undefined });
    const req403 = httpMock.expectOne('/api/routes');
    req403.flush(
      { code: 'ROUTE_NOT_ALLOWED', message: 'Locked' },
      { status: 403, statusText: 'Forbidden' },
    );
    expect(service.lastError()?.status).toBe(403);
    expect(service.lastError()?.i18nKey).toBe('shared.errors.ROUTE_NOT_ALLOWED');
    expect(service.lastError()?.retryable).toBe(false);

    // 503 ROUTING_PROVIDER_ERROR
    service.calculateRoute(start, finish).subscribe({ error: () => undefined });
    const req503 = httpMock.expectOne('/api/routes');
    req503.flush(
      { code: 'ROUTING_PROVIDER_ERROR', message: 'ORS down' },
      { status: 503, statusText: 'Service Unavailable' },
    );
    expect(service.lastError()?.status).toBe(503);
    expect(service.lastError()?.i18nKey).toBe('shared.errors.ROUTING_PROVIDER_ERROR');
    expect(service.lastError()?.retryable).toBe(true);

    // Unknown backend error code falls back cleanly to shared.errors.INTERNAL_ERROR
    service.calculateRoute(start, finish).subscribe({ error: () => undefined });
    const reqUnknown = httpMock.expectOne('/api/routes');
    reqUnknown.flush(
      { code: 'FUTURE_UNKNOWN_CODE', message: 'mystery' },
      { status: 418, statusText: 'Teapot' },
    );
    expect(service.lastError()?.i18nKey).toBe('shared.errors.INTERNAL_ERROR');

    // Sanity check HttpErrorResponse type usage
    expect(new HttpErrorResponse({ status: 503 }).status).toBe(503);
  });
});
