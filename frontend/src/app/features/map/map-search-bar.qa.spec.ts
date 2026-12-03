import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { LocationSearchResultSchema } from '../../api-client';
import { I18nService } from '../../core';
import type { MapSearchSelectionEvent } from '../../shared/contracts';
import { MAP_SEARCH_DEBOUNCE_MS, MapSearchBarComponent } from './map-search-bar.component';

/**
 * Independent QA tests for MapSearchBarComponent (AC-104, AC-105, AC-106, AC-107, AC-110, AC-112).
 */
function typeInto(input: HTMLInputElement, value: string): void {
  input.value = value;
  input.dispatchEvent(new Event('input'));
}

describe('QA MapSearchBarComponent (AC-104..107, AC-110, AC-112)', () => {
  let httpMock: HttpTestingController;
  let i18n: I18nService;

  beforeEach(() => {
    vi.useFakeTimers();
    localStorage.clear();
    TestBed.configureTestingModule({
      imports: [MapSearchBarComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    httpMock = TestBed.inject(HttpTestingController);
    i18n = TestBed.inject(I18nService);
    i18n.setLanguage('en', { syncServer: false, broadcast: false });
  });

  afterEach(() => {
    httpMock.verify();
    vi.useRealTimers();
    localStorage.clear();
  });

  it('AC-107: rapid keystrokes debounce to 1 request, distinctUntilChanged skips duplicate term, and switchMap cancels stale in-flight request', () => {
    const fixture = TestBed.createComponent(MapSearchBarComponent);
    fixture.detectChanges();
    const root = fixture.nativeElement as HTMLElement;
    const input = root.querySelector('#ot-map-search-input') as HTMLInputElement;

    // Rapid typing before 300ms produces zero HTTP calls
    typeInto(input, 'H');
    vi.advanceTimersByTime(100);
    typeInto(input, 'Ha');
    vi.advanceTimersByTime(100);
    typeInto(input, 'Hai');
    vi.advanceTimersByTime(100);
    httpMock.expectNone((req) => req.url === '/api/map/search');

    // Wait full debounce for 'Hai'
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    const staleReq = httpMock.expectOne(
      (req) => req.url === '/api/map/search' && req.params.get('q') === 'Hai',
    );
    expect(staleReq.cancelled).toBe(false);

    // Re-entering same value with whitespace padding must NOT trigger another request or cancel in-flight req
    typeInto(input, '  Hai  ');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    httpMock.expectNone((req) => req.url === '/api/map/search');
    expect(staleReq.cancelled).toBe(false);

    // Newer query cancels stale request via switchMap
    typeInto(input, 'Haifa');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    expect(staleReq.cancelled).toBe(true);

    const freshReq = httpMock.expectOne(
      (req) => req.url === '/api/map/search' && req.params.get('q') === 'Haifa',
    );
    const haifaResult: LocationSearchResultSchema = {
      place_id: 'haifa-1',
      display_name: 'Haifa, Israel',
      address: 'Haifa District',
      lat: 32.794,
      lng: 34.9896,
    };
    freshReq.flush({ query: 'Haifa', results: [haifaResult] });
    fixture.detectChanges();

    expect(fixture.componentInstance.results()).toEqual([haifaResult]);
    expect(root.querySelector('[data-testid="map-search-ambiguous"]')).toBeNull();
  });

  it('AC-104 & AC-112: cross-language queries ("חיפה" in EN UI and "Mount Carmel" in HE UI) succeed and preserve verbatim names across runtime lang flip', () => {
    const fixture = TestBed.createComponent(MapSearchBarComponent);
    fixture.detectChanges();
    const root = fixture.nativeElement as HTMLElement;
    const input = root.querySelector('#ot-map-search-input') as HTMLInputElement;

    // UI in EN, query in Hebrew
    typeInto(input, 'חיפה');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    const heQueryReq = httpMock.expectOne(
      (req) =>
        req.url === '/api/map/search' &&
        req.params.get('q') === 'חיפה' &&
        req.params.get('lang') === 'en',
    );
    heQueryReq.flush({
      query: 'חיפה',
      results: [
        { place_id: 'il-1', display_name: 'חיפה', address: 'מחוז חיפה', lat: 32.794, lng: 34.9896 },
      ],
    });
    fixture.detectChanges();
    expect(root.querySelector('[data-place-id="il-1"]')?.textContent).toContain('חיפה');

    // Switch UI to Hebrew, query in English
    i18n.setLanguage('he', { syncServer: false, broadcast: false });
    fixture.detectChanges();
    expect(root.querySelector('[data-place-id="il-1"]')?.textContent).toContain('חיפה');

    typeInto(input, 'Mount Carmel');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    const enQueryReq = httpMock.expectOne(
      (req) =>
        req.url === '/api/map/search' &&
        req.params.get('q') === 'Mount Carmel' &&
        req.params.get('lang') === 'he',
    );
    enQueryReq.flush({
      query: 'Mount Carmel',
      results: [
        {
          place_id: 'mc-1',
          display_name: 'Mount Carmel',
          address: 'Northern Israel',
          lat: 32.731,
          lng: 35.044,
        },
        {
          place_id: 'mc-2',
          display_name: 'Mount Carmel National Park',
          address: 'Haifa District',
          lat: 32.725,
          lng: 35.012,
        },
      ],
    });
    fixture.detectChanges();

    expect(root.querySelector('[data-testid="map-search-ambiguous"]')?.textContent).toContain('2');
    expect(root.querySelector('[data-place-id="mc-1"]')?.textContent).toContain('Mount Carmel');
    expect(root.textContent).not.toMatch(/\bmap\.search\./);
  });

  it('AC-105: Enter triggers immediate search; selecting result emits focus only; Set as Start/Finish emit explicit actions; clear cancels in-flight & emits cleared', () => {
    const fixture = TestBed.createComponent(MapSearchBarComponent);
    fixture.detectChanges();
    const root = fixture.nativeElement as HTMLElement;
    const input = root.querySelector('#ot-map-search-input') as HTMLInputElement;

    const actions: MapSearchSelectionEvent[] = [];
    let clearedCount = 0;
    fixture.componentInstance.locationAction.subscribe((e) => actions.push(e));
    fixture.componentInstance.cleared.subscribe(() => {
      clearedCount += 1;
    });

    typeInto(input, 'Eilat');
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }));
    const req = httpMock.expectOne(
      (r) => r.url === '/api/map/search' && r.params.get('q') === 'Eilat',
    );
    const res: LocationSearchResultSchema = {
      place_id: 'eilat-1',
      display_name: 'Eilat',
      address: 'Southern District',
      lat: 29.5577,
      lng: 34.9519,
    };
    req.flush({ query: 'Eilat', results: [res] });
    // Debounce timer firing for same query must NOT send a duplicate request after Enter
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    httpMock.expectNone((r) => r.url === '/api/map/search');
    fixture.detectChanges();

    (root.querySelector('[data-place-id="eilat-1"]') as HTMLButtonElement).click();
    fixture.detectChanges();
    expect(actions).toEqual([{ result: res, action: 'focus' }]);

    (root.querySelector('[data-testid="search-set-start"]') as HTMLButtonElement).click();
    (root.querySelector('[data-testid="search-set-finish"]') as HTMLButtonElement).click();
    expect(actions.map((a) => a.action)).toEqual(['focus', 'set_start', 'set_finish']);

    // Clear resets everything and cancels any pending debounce
    (root.querySelector('[data-testid="map-search-clear"]') as HTMLButtonElement).click();
    fixture.detectChanges();
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    httpMock.expectNone('/api/map/search');
    expect(clearedCount).toBe(1);
    expect(fixture.componentInstance.selectedResult()).toBeNull();
    expect(fixture.componentInstance.results()).toEqual([]);
  });

  it('AC-106: handles empty results, 503 provider error with working retry, 429 with Retry-After, and 429 quota without Retry-After', () => {
    const fixture = TestBed.createComponent(MapSearchBarComponent);
    fixture.detectChanges();
    const root = fixture.nativeElement as HTMLElement;
    const input = root.querySelector('#ot-map-search-input') as HTMLInputElement;

    // 1. Empty results
    typeInto(input, 'NowhereTrail999');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    httpMock
      .expectOne((r) => r.url === '/api/map/search' && r.params.get('q') === 'NowhereTrail999')
      .flush({ query: 'NowhereTrail999', results: [] });
    fixture.detectChanges();
    const emptyEl = root.querySelector('[data-testid="map-search-empty"]');
    expect(emptyEl?.textContent).toContain('NowhereTrail999');
    expect(root.querySelector('[data-testid="map-search-error"]')).toBeNull();

    // 2. 503 provider failure + Retry button recovers
    typeInto(input, 'Negev');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    httpMock
      .expectOne((r) => r.url === '/api/map/search' && r.params.get('q') === 'Negev')
      .flush(
        { code: 'GEOCODING_PROVIDER_ERROR', message: 'timeout' },
        { status: 503, statusText: 'Service Unavailable' },
      );
    fixture.detectChanges();
    const err503 = root.querySelector('[data-testid="map-search-error"]')?.textContent ?? '';
    expect(err503.length).toBeGreaterThan(5);
    expect(err503).not.toMatch(/shared\.errors|map\.search/);
    expect(root.querySelector('[data-testid="map-search-empty"]')).toBeNull();

    // Click Retry -> re-sends immediately and clears error on 200
    (root.querySelector('[data-testid="map-search-retry"]') as HTMLButtonElement).click();
    httpMock
      .expectOne((r) => r.url === '/api/map/search' && r.params.get('q') === 'Negev')
      .flush({
        query: 'Negev',
        results: [{ place_id: 'neg-1', display_name: 'Negev', lat: 30.85, lng: 34.78 }],
      });
    fixture.detectChanges();
    expect(root.querySelector('[data-testid="map-search-error"]')).toBeNull();
    expect(fixture.componentInstance.results().length).toBe(1);

    // 3. 429 with Retry-After header
    typeInto(input, 'Golan');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    httpMock
      .expectOne((r) => r.url === '/api/map/search' && r.params.get('q') === 'Golan')
      .flush(
        { code: 'RATE_LIMITED', message: 'slow down', details: { retry_after_seconds: 18 } },
        { status: 429, statusText: 'Too Many Requests', headers: { 'Retry-After': '18' } },
      );
    fixture.detectChanges();
    expect(root.querySelector('[data-testid="map-search-error"]')?.textContent).toContain('18');

    // 4. 429 GEOCODING_PROVIDER_QUOTA without Retry-After
    typeInto(input, 'Galilee');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    httpMock
      .expectOne((r) => r.url === '/api/map/search' && r.params.get('q') === 'Galilee')
      .flush(
        { code: 'GEOCODING_PROVIDER_QUOTA', message: 'quota exhausted' },
        { status: 429, statusText: 'Too Many Requests' },
      );
    fixture.detectChanges();
    const quotaText = root.querySelector('[data-testid="map-search-error"]')?.textContent ?? '';
    expect(quotaText.length).toBeGreaterThan(5);
    expect(quotaText).not.toMatch(/shared\.errors|map\.search/);
  });
});
