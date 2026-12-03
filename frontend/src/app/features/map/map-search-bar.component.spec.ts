import { HttpHeaders, provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { I18nService } from '../../core';
import {
  MOCK_LOCATION_SEARCH_RESPONSE_EN,
  MOCK_LOCATION_SEARCH_RESPONSE_HE,
  type MapSearchSelectionEvent,
} from '../../shared/contracts';
import { MAP_SEARCH_DEBOUNCE_MS, MapSearchBarComponent } from './map-search-bar.component';

describe('MapSearchBarComponent (AC-104, AC-105, AC-106, AC-107, AC-112)', () => {
  let httpMock: HttpTestingController;

  beforeEach(() => {
    vi.useFakeTimers();
    localStorage.clear();
    TestBed.configureTestingModule({
      imports: [MapSearchBarComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
    vi.useRealTimers();
  });

  function typeIntoInput(fixture: { nativeElement: HTMLElement; detectChanges(): void }, value: string): void {
    const input = fixture.nativeElement.querySelector('#ot-map-search-input') as HTMLInputElement;
    input.value = value;
    input.dispatchEvent(new Event('input'));
    fixture.detectChanges();
  }

  it('debounces rapid typing (300ms) and cancels stale in-flight requests via switchMap (AC-107)', () => {
    const fixture = TestBed.createComponent(MapSearchBarComponent);
    fixture.detectChanges();

    // Rapid keystrokes within 300ms coalesce into one HTTP request
    typeIntoInput(fixture, 'H');
    vi.advanceTimersByTime(100);
    typeIntoInput(fixture, 'Ha');
    vi.advanceTimersByTime(100);
    typeIntoInput(fixture, 'Hai');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);

    const req1 = httpMock.expectOne((r) => r.url === '/api/map/search' && r.params.get('q') === 'Hai');
    expect(req1.request.params.get('lang')).toBe('he');
    expect(req1.cancelled).toBe(false);

    // User types fuller query while req1 is still pending -> switchMap cancels req1
    typeIntoInput(fixture, 'Haifa');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);

    expect(req1.cancelled).toBe(true);
    const req2 = httpMock.expectOne(
      (r) => r.url === '/api/map/search' && r.params.get('q') === 'Haifa',
    );
    req2.flush(MOCK_LOCATION_SEARCH_RESPONSE_HE);
    fixture.detectChanges();

    const items = fixture.nativeElement.querySelectorAll('.ot-map-search__result-btn');
    expect(items).toHaveLength(2);
  });

  it('supports Hebrew & English queries regardless of UI language, shows ambiguous hint, and emits focus vs explicit Start/Finish actions (AC-104, AC-105, AC-112)', () => {
    const i18n = TestBed.inject(I18nService);
    const fixture = TestBed.createComponent(MapSearchBarComponent);
    fixture.detectChanges();

    const actions: MapSearchSelectionEvent[] = [];
    fixture.componentInstance.locationAction.subscribe((ev) => actions.push(ev));

    // Search Hebrew while UI is in English
    i18n.setLanguage('en');
    fixture.detectChanges();
    typeIntoInput(fixture, 'חיפה');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);

    const reqHe = httpMock.expectOne((r) => r.url === '/api/map/search' && r.params.get('q') === 'חיפה');
    expect(reqHe.request.params.get('lang')).toBe('en');
    reqHe.flush(MOCK_LOCATION_SEARCH_RESPONSE_HE);
    fixture.detectChanges();

    // Multiple results show ambiguous hint
    expect(fixture.nativeElement.querySelector('[data-testid="map-search-ambiguous"]')).not.toBeNull();

    // Selecting result emits focus only (does not mutate Start/Finish directly)
    const firstResultBtn = fixture.nativeElement.querySelector(
      '[data-place-id="il-haifa-1"]',
    ) as HTMLButtonElement;
    firstResultBtn.click();
    fixture.detectChanges();

    expect(actions).toHaveLength(1);
    expect(actions[0].action).toBe('focus');
    expect(actions[0].result.display_name).toBe('חיפה, ישראל');

    // Explicit Set as Start and Set as Finish actions
    const setStartBtn = fixture.nativeElement.querySelector(
      '[data-testid="search-set-start"]',
    ) as HTMLButtonElement;
    const setFinishBtn = fixture.nativeElement.querySelector(
      '[data-testid="search-set-finish"]',
    ) as HTMLButtonElement;
    setStartBtn.click();
    setFinishBtn.click();

    expect(actions.map((a) => a.action)).toEqual(['focus', 'set_start', 'set_finish']);

    // Search English while UI is in Hebrew
    i18n.setLanguage('he');
    fixture.detectChanges();
    typeIntoInput(fixture, 'Mount Carmel');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);

    const reqEn = httpMock.expectOne(
      (r) => r.url === '/api/map/search' && r.params.get('q') === 'Mount Carmel',
    );
    expect(reqEn.request.params.get('lang')).toBe('he');
    reqEn.flush(MOCK_LOCATION_SEARCH_RESPONSE_EN);
    fixture.detectChanges();

    expect(fixture.nativeElement.querySelector('[data-place-id="il-carmel-2"]')).not.toBeNull();
  });

  it('displays clear feedback for empty results, 503 outage, and 429 quota/rate limits (AC-106)', () => {
    const fixture = TestBed.createComponent(MapSearchBarComponent);
    fixture.detectChanges();

    // (a) Empty results
    typeIntoInput(fixture, 'NowherePlaceXYZ');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    httpMock
      .expectOne((r) => r.url === '/api/map/search' && r.params.get('q') === 'NowherePlaceXYZ')
      .flush({ query: 'NowherePlaceXYZ', results: [] });
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('[data-testid="map-search-empty"]')).not.toBeNull();

    // (b) 503 outage
    typeIntoInput(fixture, 'Carmel');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    httpMock
      .expectOne((r) => r.url === '/api/map/search' && r.params.get('q') === 'Carmel')
      .flush(
        { code: 'GEOCODING_PROVIDER_ERROR', message: 'Upstream timeout' },
        { status: 503, statusText: 'Service Unavailable' },
      );
    fixture.detectChanges();
    const errorEl503 = fixture.nativeElement.querySelector(
      '[data-testid="map-search-error"]',
    ) as HTMLElement;
    expect(errorEl503).not.toBeNull();

    // (c) 429 quota / rate limit with Retry-After
    typeIntoInput(fixture, 'Golan');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    httpMock
      .expectOne((r) => r.url === '/api/map/search' && r.params.get('q') === 'Golan')
      .flush(
        { code: 'RATE_LIMITED', message: 'Too many requests' },
        {
          status: 429,
          statusText: 'Too Many Requests',
          headers: new HttpHeaders({ 'Retry-After': '30' }),
        },
      );
    fixture.detectChanges();
    const errorEl429 = fixture.nativeElement.querySelector(
      '[data-testid="map-search-error"]',
    ) as HTMLElement;
    expect(errorEl429.textContent).toContain('30');
  });

  it('prevents duplicate request on Enter, allows re-searching the same term within 300ms after clear(), prevents delayed clear wipe, and falls back to INTERNAL_ERROR for unknown codes', () => {
    const fixture = TestBed.createComponent(MapSearchBarComponent);
    fixture.detectChanges();
    const input = fixture.nativeElement.querySelector('#ot-map-search-input') as HTMLInputElement;

    // (a) Type + Enter within 300ms + advance 300ms => exactly 1 HTTP request
    typeIntoInput(fixture, 'Eilat');
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }));
    const enterReq = httpMock.expectOne(
      (r) => r.url === '/api/map/search' && r.params.get('q') === 'Eilat',
    );
    enterReq.flush({ query: 'Eilat', results: MOCK_LOCATION_SEARCH_RESPONSE_HE.results });
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    httpMock.expectNone((r) => r.url === '/api/map/search');
    fixture.detectChanges();
    expect(fixture.componentInstance.results()).toHaveLength(2);

    // (b) Search "Haifa" -> clear() -> type "Haifa" within 300ms + advance 300ms => sends fresh request
    typeIntoInput(fixture, 'Haifa');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    httpMock
      .expectOne((r) => r.url === '/api/map/search' && r.params.get('q') === 'Haifa')
      .flush(MOCK_LOCATION_SEARCH_RESPONSE_HE);
    fixture.detectChanges();

    fixture.componentInstance.clear();
    fixture.detectChanges();
    vi.advanceTimersByTime(50);
    typeIntoInput(fixture, 'Haifa');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    httpMock
      .expectOne((r) => r.url === '/api/map/search' && r.params.get('q') === 'Haifa')
      .flush(MOCK_LOCATION_SEARCH_RESPONSE_HE);
    fixture.detectChanges();
    expect(fixture.componentInstance.results()).toHaveLength(2);

    // (c) Clear -> Enter within 300ms + advance 300ms => results are not wiped by a stale clear timer
    fixture.componentInstance.clear();
    vi.advanceTimersByTime(50);
    typeIntoInput(fixture, 'Safed');
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }));
    httpMock
      .expectOne((r) => r.url === '/api/map/search' && r.params.get('q') === 'Safed')
      .flush({ query: 'Safed', results: MOCK_LOCATION_SEARCH_RESPONSE_EN.results });
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    httpMock.expectNone((r) => r.url === '/api/map/search');
    fixture.detectChanges();
    expect(fixture.componentInstance.results()).toHaveLength(1);

    // (d) Unknown backend error code falls back to shared.errors.INTERNAL_ERROR
    typeIntoInput(fixture, 'UnknownErrTest');
    vi.advanceTimersByTime(MAP_SEARCH_DEBOUNCE_MS);
    httpMock
      .expectOne((r) => r.url === '/api/map/search' && r.params.get('q') === 'UnknownErrTest')
      .flush(
        { code: 'SOME_BRAND_NEW_CODE', message: 'internal' },
        { status: 418, statusText: 'Teapot' },
      );
    fixture.detectChanges();
    expect(fixture.componentInstance.error()?.i18nKey).toBe('shared.errors.INTERNAL_ERROR');
  });
});
