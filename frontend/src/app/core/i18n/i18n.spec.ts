import { Component, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import enShared from '../../../assets/i18n/shared/en.json';
import heShared from '../../../assets/i18n/shared/he.json';
import type { ContributionLevelKey, ErrorCode, RejectionCode } from '../../api-client';
import {
  DEFAULT_LANGUAGE,
  LANGUAGE_STORAGE_KEY,
  contributionLevelToI18nKey,
  difficultyLevelToI18nKey,
  errorCodeToI18nKey,
  rejectionCodeToI18nKey,
  type ComingSoonFeatureKey,
  type TextDirection,
} from '../../shared/contracts';
import { I18nService, OtDirDirective, OtDirectionality, OtTranslatePipe } from './index';

function collectLeafEntries(
  obj: Record<string, unknown>,
  prefix = '',
): Record<string, string> {
  const result: Record<string, string> = {};
  for (const [key, value] of Object.entries(obj)) {
    const path = prefix ? `${prefix}.${key}` : key;
    if (typeof value === 'string') {
      result[path] = value;
    } else if (typeof value === 'object' && value !== null) {
      Object.assign(result, collectLeafEntries(value as Record<string, unknown>, path));
    }
  }
  return result;
}

function extractPlaceholders(value: string): string[] {
  return Array.from(value.matchAll(/\{\{\s*([a-zA-Z0-9_]+)\s*\}\}/g), (m) => m[1]).sort();
}

const ALL_ERROR_CODES_MAP: Record<ErrorCode, true> = {
  BAD_REQUEST: true,
  UNAUTHORIZED: true,
  FORBIDDEN: true,
  NOT_FOUND: true,
  METHOD_NOT_ALLOWED: true,
  CONFLICT: true,
  VALIDATION_ERROR: true,
  RATE_LIMITED: true,
  INTERNAL_ERROR: true,
  SERVICE_UNAVAILABLE: true,
  INVALID_CREDENTIALS: true,
  USERNAME_TAKEN: true,
  EMAIL_TAKEN: true,
  SESSION_EXPIRED: true,
  SESSION_REVOKED: true,
  ACCOUNT_INACTIVE: true,
  CSRF_VALIDATION_FAILED: true,
  ROUTE_NOT_ALLOWED: true,
  RESERVATION_EXPIRED: true,
  REQUEST_ID_EXPIRED: true,
  REQUEST_ID_CONFLICT: true,
  REQUEST_IN_FLIGHT: true,
  IDEMPOTENCY_KEY_MISMATCH: true,
  EMPTY_FILE: true,
  UNSUPPORTED_FORMAT: true,
  MALFORMED_XML: true,
  UNSAFE_XML: true,
  INVALID_COORDINATE: true,
  DEGENERATE_GEOMETRY: true,
  FILE_TOO_LARGE: true,
  TOO_MANY_POINTS: true,
  DRAFT_LIMIT_EXCEEDED: true,
  DUPLICATE_UPLOAD: true,
  STORAGE_FAILURE: true,
  ROUTING_PROVIDER_ERROR: true,
  ROUTING_PROVIDER_QUOTA: true,
  ROUTE_CONTINUITY_FAILED: true,
  GEOCODING_PROVIDER_ERROR: true,
  GEOCODING_PROVIDER_QUOTA: true,
  VIEWPORT_TOO_LARGE: true,
  BATCH_IMPORT_ALREADY_RUNNING: true,
};

const ALL_REJECTION_CODES: readonly RejectionCode[] = [
  'DEGENERATE_GEOMETRY',
  'OUTSIDE_SERVICE_AREA',
  'QUALITY_RULE_FAILED',
];

const ALL_CONTRIBUTION_LEVELS: readonly ContributionLevelKey[] = [
  'explorer',
  'adventurer',
  'trailblazer',
  'trail_master',
];

const ALL_COMING_SOON_KEYS: readonly ComingSoonFeatureKey[] = [
  'save_route',
  'my_routes',
  'add_waypoint',
  'ai_route_planner',
];

@Component({
  standalone: true,
  imports: [OtDirDirective, OtTranslatePipe],
  template: `
    <section otDir (otDirChange)="lastDir.set($event)" data-testid="host">
      <p data-testid="greeting">
        {{ 'shared.nav.greeting' | otTranslate: { firstName: 'Eyal', lastName: 'Cohen' } }}
      </p>
      <p data-testid="draft">{{ draftInput() }}</p>
      <p data-testid="markers">{{ selectedMarkers().join(',') }}</p>
    </section>
  `,
})
class RuntimeSwitchHostComponent {
  readonly draftInput = signal('My_Carmel_Trail_01.gpx');
  readonly selectedMarkers = signal(['start:32.6,35.0', 'finish:32.7,35.1']);
  readonly lastDir = signal<TextDirection | null>(null);
}

describe('Shared i18n catalogs & Core I18nService / OtDirectionality (AC-109, AC-110)', () => {
  beforeEach(() => {
    localStorage.clear();
    document.documentElement.removeAttribute('lang');
    document.documentElement.removeAttribute('dir');
    TestBed.configureTestingModule({});
  });

  afterEach(() => {
    localStorage.clear();
  });

  it('maintains 100% key and placeholder parity between he.json and en.json with non-empty translations', () => {
    const heEntries = collectLeafEntries(heShared as Record<string, unknown>);
    const enEntries = collectLeafEntries(enShared as Record<string, unknown>);

    expect(Object.keys(heEntries).sort()).toEqual(Object.keys(enEntries).sort());

    for (const [key, heVal] of Object.entries(heEntries)) {
      const enVal = enEntries[key];
      expect(heVal.trim().length, `he key ${key} must be non-empty`).toBeGreaterThan(0);
      expect(enVal.trim().length, `en key ${key} must be non-empty`).toBeGreaterThan(0);
      expect(extractPlaceholders(heVal), `placeholder mismatch at ${key}`).toEqual(
        extractPlaceholders(enVal),
      );
    }
  });

  it('covers all 41 ErrorCodes, all RejectionCodes, all 4 contribution levels, difficulty 1-3, and all 4 Coming Soon items', () => {
    const i18n = TestBed.inject(I18nService);
    const errorCodes = Object.keys(ALL_ERROR_CODES_MAP) as ErrorCode[];
    expect(errorCodes).toHaveLength(41);

    for (const code of errorCodes) {
      const key = errorCodeToI18nKey(code);
      expect(i18n.hasKey(key, 'he'), `Missing he translation for ${code}`).toBe(true);
      expect(i18n.hasKey(key, 'en'), `Missing en translation for ${code}`).toBe(true);
      expect(i18n.translate(key, undefined, 'he')).not.toBe(key);
      expect(i18n.translate(key, undefined, 'en')).not.toBe(key);
    }

    for (const rejection of ALL_REJECTION_CODES) {
      const key = rejectionCodeToI18nKey(rejection);
      expect(i18n.translate(key, undefined, 'he')).not.toBe(key);
      expect(i18n.translate(key, undefined, 'en')).not.toBe(key);
    }

    for (const levelKey of ALL_CONTRIBUTION_LEVELS) {
      const key = contributionLevelToI18nKey(levelKey);
      expect(i18n.hasKey(key, 'he')).toBe(true);
      expect(i18n.hasKey(key, 'en')).toBe(true);
    }

    for (const diff of [1, 2, 3] as const) {
      const key = difficultyLevelToI18nKey(diff);
      expect(i18n.hasKey(key, 'he')).toBe(true);
      expect(i18n.hasKey(key, 'en')).toBe(true);
    }
    expect(i18n.translate('shared.difficulty.externalConnectorNote', undefined, 'en')).toContain(
      '4x4',
    );
    expect(i18n.translate('shared.difficulty.externalConnectorNote', undefined, 'he')).toContain(
      '4x4',
    );

    for (const feature of ALL_COMING_SOON_KEYS) {
      expect(i18n.hasKey(`shared.comingSoon.${feature}.label`, 'he')).toBe(true);
      expect(i18n.hasKey(`shared.comingSoon.${feature}.label`, 'en')).toBe(true);
      expect(i18n.hasKey(`shared.comingSoon.${feature}.description`, 'he')).toBe(true);
      expect(i18n.hasKey(`shared.comingSoon.${feature}.description`, 'en')).toBe(true);
    }

    expect(i18n.translate('shared.comingSoon.ai_route_planner.description', undefined, 'en')).toContain(
      'Multi-Stop AI Planning',
    );
    expect(i18n.translate('shared.comingSoon.ai_route_planner.description', undefined, 'he')).toContain(
      'Multi-Stop AI Planning',
    );
  });

  it('defaults to Hebrew RTL and switches RTL <-> LTR at runtime without state loss', () => {
    const i18n = TestBed.inject(I18nService);
    const directionality = TestBed.inject(OtDirectionality);
    const changes: TextDirection[] = [];
    const sub = directionality.change.subscribe((dir) => changes.push(dir));

    expect(i18n.language()).toBe(DEFAULT_LANGUAGE);
    expect(directionality.value).toBe('rtl');
    expect(document.documentElement.getAttribute('lang')).toBe('he');
    expect(document.documentElement.getAttribute('dir')).toBe('rtl');

    const fixture = TestBed.createComponent(RuntimeSwitchHostComponent);
    fixture.detectChanges();

    const hostEl = fixture.nativeElement.querySelector('[data-testid="host"]') as HTMLElement;
    const greetingEl = fixture.nativeElement.querySelector('[data-testid="greeting"]') as HTMLElement;
    const draftEl = fixture.nativeElement.querySelector('[data-testid="draft"]') as HTMLElement;
    const markersEl = fixture.nativeElement.querySelector('[data-testid="markers"]') as HTMLElement;

    expect(hostEl.getAttribute('dir')).toBe('rtl');
    expect(greetingEl.textContent?.trim()).toBe('שלום, Eyal Cohen');

    // Switch to English LTR
    i18n.setLanguage('en');
    fixture.detectChanges();

    expect(document.documentElement.getAttribute('lang')).toBe('en');
    expect(document.documentElement.getAttribute('dir')).toBe('ltr');
    expect(directionality.value).toBe('ltr');
    expect(directionality.valueSignal()).toBe('ltr');
    expect(hostEl.getAttribute('dir')).toBe('ltr');
    expect(localStorage.getItem(LANGUAGE_STORAGE_KEY)).toBe('en');
    expect(greetingEl.textContent?.trim()).toBe('Hello, Eyal Cohen');
    // Component state preserved verbatim
    expect(draftEl.textContent?.trim()).toBe('My_Carmel_Trail_01.gpx');
    expect(markersEl.textContent?.trim()).toBe('start:32.6,35.0,finish:32.7,35.1');

    // Switch back to Hebrew RTL
    i18n.toggleLanguage();
    fixture.detectChanges();

    expect(document.documentElement.getAttribute('lang')).toBe('he');
    expect(document.documentElement.getAttribute('dir')).toBe('rtl');
    expect(changes).toEqual(['ltr', 'rtl']);
    expect(fixture.componentInstance.lastDir()).toBe('rtl');
    expect(draftEl.textContent?.trim()).toBe('My_Carmel_Trail_01.gpx');

    sub.unsubscribe();
  });

  it('supports registering feature scopes dynamically at runtime', () => {
    const i18n = TestBed.inject(I18nService);
    i18n.registerScope('map', {
      he: { search: { placeholder: 'חיפוש מיקום' } },
      en: { search: { placeholder: 'Search location' } },
    });

    expect(i18n.translate('map.search.placeholder', undefined, 'he')).toBe('חיפוש מיקום');
    expect(i18n.translate('map.search.placeholder', undefined, 'en')).toBe('Search location');
  });

  it('skips syncHandler (no redundant PATCH or broadcast) when selecting the already-active language', () => {
    const i18n = TestBed.inject(I18nService);
    const syncSpy = vi.fn();
    i18n.setLanguageSyncHandler(syncSpy);

    // Already 'he' -> no-op must not invoke syncHandler
    i18n.setLanguage('he');
    expect(syncSpy).not.toHaveBeenCalled();

    // Actual change -> invokes syncHandler once
    i18n.setLanguage('en');
    expect(syncSpy).toHaveBeenCalledTimes(1);
    expect(syncSpy).toHaveBeenCalledWith('en', { syncServer: true, broadcast: true });

    // Selecting 'en' again -> no-op
    i18n.setLanguage('en');
    expect(syncSpy).toHaveBeenCalledTimes(1);
  });
});
