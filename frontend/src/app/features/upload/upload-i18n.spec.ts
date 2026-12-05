import { TestBed } from '@angular/core/testing';
import { beforeEach, describe, expect, it } from 'vitest';
import enUpload from '../../../assets/i18n/upload/en.json';
import heUpload from '../../../assets/i18n/upload/he.json';
import type { RejectionCode } from '../../api-client';
import { I18nService } from '../../core/i18n';
import { rejectionCodeToI18nKey } from '../../shared/contracts';
import { registerUploadI18nScope } from './upload-i18n';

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

describe('Upload i18n catalogs & registration (AC-109, AC-110)', () => {
  beforeEach(() => {
    localStorage.clear();
    TestBed.configureTestingModule({});
  });

  it('maintains 100% key and {{placeholder}} parity between he.json and en.json with non-empty values', () => {
    const heEntries = collectLeafEntries(heUpload as Record<string, unknown>);
    const enEntries = collectLeafEntries(enUpload as Record<string, unknown>);

    expect(Object.keys(heEntries).length).toBeGreaterThan(35);
    expect(Object.keys(heEntries).sort()).toEqual(Object.keys(enEntries).sort());

    for (const [key, heValue] of Object.entries(heEntries)) {
      const enValue = enEntries[key];
      expect(heValue.trim().length, `he key "${key}" must be non-empty`).toBeGreaterThan(0);
      expect(enValue.trim().length, `en key "${key}" must be non-empty`).toBeGreaterThan(0);
      expect(extractPlaceholders(heValue), `placeholder mismatch at "${key}"`).toEqual(
        extractPlaceholders(enValue),
      );
      expect(/[\u0590-\u05FF]/.test(heValue), `he key "${key}" must contain Hebrew text`).toBe(
        true,
      );
      expect(/[\u0590-\u05FF]/.test(enValue), `en key "${key}" must not contain Hebrew text`).toBe(
        false,
      );
    }
  });

  it('registers the upload scope idempotently and resolves all rejection codes in he and en', () => {
    const i18n = TestBed.inject(I18nService);
    const versionBefore = i18n.catalogVersion();

    registerUploadI18nScope(i18n);
    const versionAfterFirst = i18n.catalogVersion();
    expect(versionAfterFirst).toBe(versionBefore + 1);

    registerUploadI18nScope(i18n);
    expect(i18n.catalogVersion()).toBe(versionAfterFirst);

    const rejectionCodes: readonly RejectionCode[] = [
      'DEGENERATE_GEOMETRY',
      'OUTSIDE_SERVICE_AREA',
      'QUALITY_RULE_FAILED',
    ];
    for (const code of rejectionCodes) {
      const key = rejectionCodeToI18nKey(code);
      expect(i18n.hasKey(key, 'en')).toBe(true);
      expect(i18n.hasKey(key, 'he')).toBe(true);
      expect(i18n.translate(key, undefined, 'en')).not.toBe(key);
      expect(i18n.translate(key, undefined, 'he')).not.toBe(key);
    }
  });
});
