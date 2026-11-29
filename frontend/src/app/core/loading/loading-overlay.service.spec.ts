import { HttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { Subject, firstValueFrom, throwError } from 'rxjs';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { provideOnTrackCore } from '../providers';
import { LoadingOverlayService } from './index';

describe('LoadingOverlayService (FR-015, AC-49)', () => {
  let loading: LoadingOverlayService;
  let http: HttpClient;
  let httpMock: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [provideOnTrackCore(), provideHttpClientTesting(), provideRouter([])],
    });
    loading = TestBed.inject(LoadingOverlayService);
    http = TestBed.inject(HttpClient);
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    loading.reset();
    httpMock.verify();
  });

  it('tracks nested ref-counted show/hide calls with idempotent release callbacks', () => {
    expect(loading.active()).toBe(false);

    const releaseA = loading.show();
    const releaseB = loading.show('shared.loading.default');
    expect(loading.active()).toBe(true);

    releaseA();
    // Idempotent second call must not decrement again
    releaseA();
    expect(loading.active()).toBe(true);

    releaseB();
    expect(loading.active()).toBe(false);
  });

  it('activates on track(obs$) subscribe and cleans up on completion and error', async () => {
    const subject = new Subject<string>();
    const tracked$ = loading.track(subject.asObservable());
    expect(loading.active()).toBe(false);

    const resultPromise = firstValueFrom(tracked$);
    expect(loading.active()).toBe(true);

    subject.next('route-ok');
    subject.complete();
    expect(await resultPromise).toBe('route-ok');
    expect(loading.active()).toBe(false);

    const errPromise = firstValueFrom(loading.track(throwError(() => new Error('boom')))).catch(
      () => 'caught',
    );
    expect(await errPromise).toBe('caught');
    expect(loading.active()).toBe(false);
  });

  it('never auto-activates during auth or batch import HTTP requests', () => {
    http.post('/api/auth/login', { username: 'u', password: 'p' }).subscribe();
    expect(loading.active()).toBe(false);
    httpMock.expectOne('/api/auth/login').flush({});

    http.post('/api/admin/imports', { source: 'cloud' }).subscribe();
    expect(loading.active()).toBe(false);
    httpMock.expectOne('/api/admin/imports').flush({});
  });

  it('removes the exact entry by id on out-of-order release while keeping hide() LIFO', () => {
    const releaseA = loading.show('custom.loading.first');
    const releaseB = loading.show('custom.loading.second');
    expect(loading.messageKey()).toBe('custom.loading.second');

    // Out-of-order: A finishes before B -> B's message must remain displayed!
    releaseA();
    expect(loading.active()).toBe(true);
    expect(loading.messageKey()).toBe('custom.loading.second');

    // Releasing A again is idempotent and does not pop B
    releaseA();
    expect(loading.active()).toBe(true);
    expect(loading.messageKey()).toBe('custom.loading.second');

    releaseB();
    expect(loading.active()).toBe(false);
    expect(loading.messageKey()).toBe('shared.loading.default');

    // Manual LIFO hide() still pops top entry
    loading.show('custom.loading.one');
    loading.show('custom.loading.two');
    loading.hide();
    expect(loading.active()).toBe(true);
    expect(loading.messageKey()).toBe('custom.loading.one');
    loading.hide();
    expect(loading.active()).toBe(false);
  });
});
