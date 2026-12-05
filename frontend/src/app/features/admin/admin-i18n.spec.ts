import { readFileSync, readdirSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { TestBed } from '@angular/core/testing';
import { beforeEach, describe, expect, it } from 'vitest';
import enAdmin from '../../../assets/i18n/admin/en.json';
import heAdmin from '../../../assets/i18n/admin/he.json';
import { I18nService } from '../../core/i18n';
import { registerAdminI18nScope } from './admin-i18n';

const ADMIN_DIR = dirname(fileURLToPath(import.meta.url));
const I18N_DIR = resolve(ADMIN_DIR, '..', '..', '..', 'assets', 'i18n', 'admin');

const COMPONENT_FILES = [
  'admin-shell.component.ts',
  'admin-config-page.component.ts',
  'admin-repository-map-page.component.ts',
  'admin-users-page.component.ts',
  'admin-imports-page.component.ts',
  'admin-playground-page.component.ts',
];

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

function readSource(name: string): string {
  return readFileSync(join(ADMIN_DIR, name), 'utf8');
}

function extractTemplate(source: string): string {
  const match = /template:\s*`([\s\S]*?)`,\s*(?:styles|\}\))/.exec(source);
  if (!match) {
    throw new Error('template literal not found');
  }
  return match[1] ?? '';
}

function extractStyles(source: string): string {
  const match = /styles:\s*\[\s*`([\s\S]*?)`,?\s*\]/.exec(source);
  return match?.[1] ?? '';
}

function listSourceFiles(): string[] {
  return readdirSync(ADMIN_DIR).filter(
    (name) => name.endsWith('.ts') && !name.endsWith('.spec.ts') && !name.endsWith('.d.ts'),
  );
}

describe('Admin i18n catalogs, registration & static RTL/strings audit (AC-109, AC-110, AC-112)', () => {
  beforeEach(() => {
    localStorage.clear();
    TestBed.configureTestingModule({});
  });

  it('maintains 100% key and {{placeholder}} parity between he.json and en.json with non-empty values', () => {
    const heEntries = collectLeafEntries(heAdmin as Record<string, unknown>);
    const enEntries = collectLeafEntries(enAdmin as Record<string, unknown>);

    expect(Object.keys(heEntries).length).toBeGreaterThan(60);
    expect(Object.keys(heEntries).sort()).toEqual(Object.keys(enEntries).sort());

    for (const [key, heValue] of Object.entries(heEntries)) {
      const enValue = enEntries[key];
      expect(heValue.trim().length, `he key "${key}" must be non-empty`).toBeGreaterThan(0);
      expect(enValue.trim().length, `en key "${key}" must be non-empty`).toBeGreaterThan(0);
      expect(extractPlaceholders(heValue), `placeholder mismatch at "${key}"`).toEqual(
        extractPlaceholders(enValue),
      );
      expect(/[\u0590-\u05FF]/.test(heValue), `he key "${key}" must contain Hebrew text`).toBe(true);
      expect(/[\u0590-\u05FF]/.test(enValue), `en key "${key}" must not contain stray Hebrew`).toBe(
        false,
      );
    }
  });

  it('registers the admin scope idempotently without bumping catalogVersion on repeated calls', () => {
    const i18n = TestBed.inject(I18nService);
    const versionBefore = i18n.catalogVersion();

    registerAdminI18nScope(i18n);
    const versionAfterFirst = i18n.catalogVersion();
    expect(versionAfterFirst).toBe(versionBefore + 1);

    registerAdminI18nScope(i18n);
    expect(i18n.catalogVersion()).toBe(versionAfterFirst);

    expect(i18n.translate('admin.map.actions.loadAllTracks', undefined, 'en')).toBe(
      'Load all tracks',
    );
    expect(i18n.translate('admin.map.actions.loadAllPoints', undefined, 'en')).toBe(
      'Load all points',
    );
    expect(i18n.translate('admin.imports.actions.cloud', undefined, 'en')).toBe(
      'Update Tracks from Cloud',
    );
    expect(i18n.translate('admin.imports.actions.server', undefined, 'en')).toBe(
      'Update Tracks from Server local',
    );
  });

  it('resolves every referenced admin.* and shared.* translation key in both he and en', () => {
    const i18n = TestBed.inject(I18nService);
    registerAdminI18nScope(i18n);

    const keys = new Set<string>();
    for (const file of listSourceFiles()) {
      const source = readSource(file);
      for (const m of source.matchAll(/'((?:admin|shared)\.[A-Za-z0-9_.]+)'/g)) {
        const key = m[1] ?? '';
        if (!key.endsWith('.')) {
          keys.add(key);
        }
      }
      for (const m of source.matchAll(
        /(?:titleKey|descriptionKey|labelKey|hintKey|errorKey)="((?:admin|shared)\.[A-Za-z0-9_.]+)"/g,
      )) {
        keys.add(m[1] ?? '');
      }
    }

    expect(keys.size).toBeGreaterThan(50);

    const missing: string[] = [];
    for (const key of keys) {
      for (const lang of ['he', 'en'] as const) {
        if (!i18n.hasKey(key, lang)) {
          missing.push(`${lang}:${key}`);
        }
      }
    }
    expect(missing).toEqual([]);
  });

  it('templates contain zero hardcoded UI text nodes or static literal a11y attributes (AC-110)', () => {
    for (const file of COMPONENT_FILES) {
      const template = extractTemplate(readSource(file));

      const staticAttrs = [
        ...template.matchAll(/(?<![[\w.-])(placeholder|aria-label|title|alt|label)="([^"]*)"/g),
      ];
      const literalAttrs = staticAttrs.filter(([, , value]) =>
        /[A-Za-z\u0590-\u05FF]/.test(value ?? ''),
      );
      expect(literalAttrs.map((m) => m[0]), file).toEqual([]);

      const textOnly = template
        .replace(/\{\{[\s\S]*?\}\}/g, ' ')
        .replace(/@let\s+[^;]+;/g, ' ')
        .replace(/@(?:if|for|else if|switch|case)\s*\([^{]*\)\s*\{/g, ' ')
        .replace(/@else\s*\{/g, ' ')
        .replace(/<[^>]*>/g, '\u0000')
        .split('\u0000')
        .map((chunk) => chunk.replace(/&[a-z]+;/g, ' ').replace(/[{}]/g, ' ').trim())
        .filter((chunk) => chunk.length > 0);
      const wordy = textOnly.filter((chunk) => /[A-Za-z\u0590-\u05FF]/.test(chunk));
      expect(wordy, file).toEqual([]);
    }
  });

  it('uses CSS logical properties only, no hardcoded dir attributes, and stays under style budget (AC-112)', () => {
    const physicalCss =
      /(?<![-\w])(?:margin-(?:left|right)|padding-(?:left|right)|border-(?:left|right)(?:-\w+)?|left|right|float)\s*:|text-align\s*:\s*(?:left|right)/;

    for (const file of COMPONENT_FILES) {
      const source = readSource(file);
      const styles = extractStyles(source);
      const template = extractTemplate(source);

      expect(styles.length, `${file} must have component styles`).toBeGreaterThan(100);
      expect(Buffer.byteLength(styles, 'utf8'), `${file} styles under 4kB budget`).toBeLessThan(
        4096,
      );

      const physicalMatches = styles
        .split(/[;{}]/)
        .map((decl) => decl.trim())
        .filter((decl) => decl.length > 0 && physicalCss.test(`${decl};`));
      expect(physicalMatches, file).toEqual([]);

      const fourValue = [...styles.matchAll(/(?<![-\w])(?:margin|padding)\s*:\s*([^;]+);/g)].filter(
        (m) => (m[1] ?? '').trim().split(/\s+/).length >= 4 && !(m[1] ?? '').includes('var('),
      );
      expect(fourValue.map((m) => m[0]), file).toEqual([]);

      expect(template, file).not.toMatch(/style="[^"]*(?:left|right)\s*:/);
      expect(template, file).not.toMatch(/\bdir="(?:ltr|rtl)"/);
    }
  });

  it('exposes zero secrets or credential field names in admin JSON catalogs and sources (AC-47)', () => {
    const rawFiles = [
      readFileSync(join(I18N_DIR, 'he.json'), 'utf8'),
      readFileSync(join(I18N_DIR, 'en.json'), 'utf8'),
      ...listSourceFiles().map((f) => readSource(f)),
    ];
    for (const content of rawFiles) {
      expect(content).not.toMatch(/password_hash|smtp_password|database_url|api_key|secret_key/i);
    }
  });
});
