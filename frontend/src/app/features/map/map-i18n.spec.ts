import { TestBed } from '@angular/core/testing';
import { beforeEach, describe, expect, it } from 'vitest';
import enMap from '../../../assets/i18n/map/en.json';
import heMap from '../../../assets/i18n/map/he.json';
import { I18nService } from '../../core/i18n';
import { registerMapI18nScope } from './map-i18n';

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
  return Array.from(value.matchAll(/\{\{\s*([a-zA-Z0-9_]+)\s*\}\}/g), (match) => match[1]).sort();
}

describe('Map i18n catalogs & registration (AC-109, AC-110)', () => {
  beforeEach(() => {
    localStorage.clear();
    TestBed.configureTestingModule({});
  });

  it('maintains 100% key and {{placeholder}} parity between he.json and en.json with non-empty values', () => {
    const heEntries = collectLeafEntries(heMap as Record<string, unknown>);
    const enEntries = collectLeafEntries(enMap as Record<string, unknown>);

    expect(Object.keys(heEntries).length).toBeGreaterThan(30);
    expect(Object.keys(heEntries).sort()).toEqual(Object.keys(enEntries).sort());

    for (const [key, heValue] of Object.entries(heEntries)) {
      const enValue = enEntries[key];
      expect(heValue.trim().length, `he key "${key}" must be non-empty`).toBeGreaterThan(0);
      expect(enValue.trim().length, `en key "${key}" must be non-empty`).toBeGreaterThan(0);
      expect(extractPlaceholders(heValue), `placeholder mismatch at "${key}"`).toEqual(
        extractPlaceholders(enValue),
      );
    }
  });

  it('registers the map scope idempotently without bumping catalogVersion on repeated calls', () => {
    const i18n = TestBed.inject(I18nService);
    const versionBefore = i18n.catalogVersion();

    registerMapI18nScope(i18n);
    const versionAfterFirst = i18n.catalogVersion();
    expect(versionAfterFirst).toBe(versionBefore + 1);

    registerMapI18nScope(i18n);
    expect(i18n.catalogVersion()).toBe(versionAfterFirst);

    expect(i18n.translate('map.actions.createTrack', undefined, 'en')).toBe('Create Track');
    expect(i18n.translate('map.actions.createTrack', undefined, 'he')).toBe('צור מסלול');
    expect(i18n.translate('map.actions.createGpx', undefined, 'en')).toBe('Create GPX File');
    expect(i18n.translate('map.actions.clearAll', undefined, 'en')).toBe('Clear All');
  });
});
