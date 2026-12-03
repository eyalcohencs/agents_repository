import { TestBed } from '@angular/core/testing';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import enAuth from '../../../assets/i18n/auth/en.json';
import heAuth from '../../../assets/i18n/auth/he.json';
import { I18nService } from '../../core/i18n';
import { registerAuthI18nScope } from './auth-i18n';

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

describe('Auth i18n catalogs & registerAuthI18nScope (AC-110)', () => {
  beforeEach(() => {
    localStorage.clear();
    TestBed.configureTestingModule({});
  });

  afterEach(() => {
    localStorage.clear();
  });

  it('maintains 100% key and placeholder parity between auth/he.json and auth/en.json with non-empty values', () => {
    const heEntries = collectLeafEntries(heAuth as Record<string, unknown>);
    const enEntries = collectLeafEntries(enAuth as Record<string, unknown>);

    expect(Object.keys(heEntries).sort()).toEqual(Object.keys(enEntries).sort());
    expect(Object.keys(heEntries).length).toBeGreaterThan(20);

    for (const [key, heVal] of Object.entries(heEntries)) {
      const enVal = enEntries[key];
      expect(heVal.trim().length, `he key ${key} must be non-empty`).toBeGreaterThan(0);
      expect(enVal.trim().length, `en key ${key} must be non-empty`).toBeGreaterThan(0);
      expect(extractPlaceholders(heVal), `placeholder mismatch at ${key}`).toEqual(
        extractPlaceholders(enVal),
      );
    }
  });

  it('registers the auth scope idempotently and resolves exact SPEC strings', () => {
    const i18n = TestBed.inject(I18nService);
    const versionBefore = i18n.catalogVersion();

    registerAuthI18nScope(i18n);
    const versionAfterFirst = i18n.catalogVersion();
    expect(versionAfterFirst).toBe(versionBefore + 1);

    // Calling again is a no-op (idempotent)
    registerAuthI18nScope(i18n);
    expect(i18n.catalogVersion()).toBe(versionAfterFirst);

    expect(i18n.translate('auth.login.invalidCredentials', undefined, 'en')).toBe(
      '* Invalid username or password',
    );
    expect(i18n.translate('auth.login.forgotPasswordContactSupport', undefined, 'en')).toBe(
      'Forgot password? contact support',
    );
    expect(i18n.translate('auth.notFound.title', undefined, 'en')).toBe('Page not found!');
  });
});
