import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  LOGOUT_PENDING_STORAGE_KEY,
  MOCK_HEALTH_RESPONSE,
  MOCK_LOGOUT_RESPONSE,
  MOCK_PUBLIC_CONFIG_RESPONSE,
} from '../../shared/contracts';
import {
  DEFAULT_SUPPORT_EMAIL,
  HEALTH_POLL_INTERVAL_MS,
  HealthMonitorService,
  sanitizeSupportEmail,
} from './index';

describe('HealthMonitorService (AC-11, AC-48)', () => {
  let service: HealthMonitorService;
  let httpMock: HttpTestingController;

  beforeEach(() => {
    vi.useFakeTimers();
    localStorage.clear();
    TestBed.configureTestingModule({
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    service = TestBed.inject(HealthMonitorService);
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    service.stop();
    httpMock.verify();
    localStorage.clear();
    vi.useRealTimers();
  });

  it('polls /api/health every 60s, loads support_email from public config, toggles outage state, and retries pending logout on recovery', () => {
    localStorage.setItem(
      LOGOUT_PENDING_STORAGE_KEY,
      JSON.stringify({
        sessionId: 'sess_pending_1',
        failedAt: '2026-01-01T00:00:00Z',
        attempts: 1,
      }),
    );

    service.start();
    vi.advanceTimersByTime(0);

    // Initial public config fetch + immediate health check (t=0)
    httpMock.expectOne('/api/config/public').flush(MOCK_PUBLIC_CONFIG_RESPONSE);
    expect(service.supportEmail()).toBe(MOCK_PUBLIC_CONFIG_RESPONSE.support_email);
    expect(service.supportMailtoHref()).toBe(
      `mailto:${MOCK_PUBLIC_CONFIG_RESPONSE.support_email}`,
    );

    // Fail first health check -> unhealthy
    httpMock
      .expectOne('/api/health')
      .flush({ code: 'SERVICE_UNAVAILABLE', message: 'down' }, { status: 503, statusText: 'Down' });
    expect(service.isHealthy()).toBe(false);
    expect(service.state().degradedSince).not.toBeNull();

    // Advance 60s -> health recovers -> healthy + triggers retryPendingLogout
    vi.advanceTimersByTime(HEALTH_POLL_INTERVAL_MS);
    httpMock.expectOne('/api/health').flush(MOCK_HEALTH_RESPONSE);
    expect(service.isHealthy()).toBe(true);
    expect(service.state().degradedSince).toBeNull();

    const retryReq = httpMock.expectOne('/api/auth/logout');
    expect(retryReq.request.body).toEqual({ expected_session_id: 'sess_pending_1' });
    retryReq.flush(MOCK_LOGOUT_RESPONSE);
    expect(localStorage.getItem(LOGOUT_PENDING_STORAGE_KEY)).toBeNull();
  });

  it('falls back to support@ontrack.local when /api/config/public fails', () => {
    service.start();
    vi.advanceTimersByTime(0);
    httpMock.expectOne('/api/config/public').flush({}, { status: 503, statusText: 'Down' });
    httpMock.expectOne('/api/health').flush(MOCK_HEALTH_RESPONSE);

    expect(service.supportEmail()).toBe(DEFAULT_SUPPORT_EMAIL);
    expect(service.supportMailtoHref()).toBe(`mailto:${DEFAULT_SUPPORT_EMAIL}`);
    expect(service.isHealthy()).toBe(true);
  });

  it('QA edge cases: marks unhealthy on HTTP 200 degraded database payload and ignores duplicate start() calls', () => {
    service.start();
    // Duplicate start() must NOT issue a second public config fetch or duplicate health poll.
    service.start();
    vi.advanceTimersByTime(0);

    httpMock.expectOne('/api/config/public').flush(MOCK_PUBLIC_CONFIG_RESPONSE);
    httpMock
      .expectOne('/api/health')
      .flush({ status: 'degraded', database: 'error' }, { status: 200, statusText: 'OK' });

    expect(service.isHealthy()).toBe(false);
    expect(service.state().degradedSince).not.toBeNull();
  });

  it('sanitizes malicious or malformed support_email values to DEFAULT_SUPPORT_EMAIL', () => {
    expect(sanitizeSupportEmail('support@ontrack.example')).toBe('support@ontrack.example');
    expect(sanitizeSupportEmail('  help+team@ontrack.org  ')).toBe('help+team@ontrack.org');

    for (const invalid of [
      '',
      '   ',
      'support@ontrack.local?bcc=evil@attacker.test&subject=phish',
      'a@b.com\r\nBcc: evil@attacker.test',
      'a@b.com,evil@attacker.test',
      'a@b.com;evil@attacker.test',
      '"quoted"@ontrack.local',
      'javascript:alert(1)',
      'no-domain@localhost',
    ]) {
      expect(sanitizeSupportEmail(invalid)).toBe(DEFAULT_SUPPORT_EMAIL);
    }

    service.start();
    vi.advanceTimersByTime(0);
    httpMock.expectOne('/api/config/public').flush({
      ...MOCK_PUBLIC_CONFIG_RESPONSE,
      support_email: 'support@ontrack.local?bcc=evil@attacker.test',
    });
    httpMock.expectOne('/api/health').flush(MOCK_HEALTH_RESPONSE);

    expect(service.supportEmail()).toBe(DEFAULT_SUPPORT_EMAIL);
    expect(service.supportMailtoHref()).toBe(`mailto:${DEFAULT_SUPPORT_EMAIL}`);
  });

  it('unsubscribes an in-flight initial /api/health request when stop() is called', () => {
    service.start();
    vi.advanceTimersByTime(0);

    httpMock.expectOne('/api/config/public').flush(MOCK_PUBLIC_CONFIG_RESPONSE);
    const pendingHealthReq = httpMock.expectOne('/api/health');
    expect(pendingHealthReq.cancelled).toBe(false);

    service.stop();
    expect(pendingHealthReq.cancelled).toBe(true);
    expect(service.isHealthy()).toBe(true);
  });
});
