import { readFileSync, readdirSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { TestBed } from '@angular/core/testing';
import { beforeEach, describe, expect, it } from 'vitest';
import { I18nService } from '../../core/i18n';
import { registerAuthI18nScope } from './auth-i18n';

/**
 * QA static audit for T-021 (AC-109, AC-110, AC-112):
 *  - zero hardcoded UI strings in templates,
 *  - he/en catalog key + placeholder parity (and Hebrew values really are Hebrew),
 *  - every referenced translation key resolves in both languages,
 *  - CSS logical properties only, component style budget < 4kB.
 */
const FEATURES_DIR = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const I18N_DIR = resolve(FEATURES_DIR, '..', '..', 'assets', 'i18n', 'auth');

const COMPONENT_FILES = [
  'auth/login-page.component.ts',
  'auth/register-page.component.ts',
  'legal/legal-page.component.ts',
  'not-found/not-found-page.component.ts',
];

const NON_SPEC_SOURCE_DIRS = ['auth', 'legal', 'not-found'];

function read(rel: string): string {
  return readFileSync(join(FEATURES_DIR, rel), 'utf8');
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

function flatten(obj: unknown, prefix = ''): Map<string, string> {
  const out = new Map<string, string>();
  if (typeof obj === 'string') {
    out.set(prefix, obj);
    return out;
  }
  if (obj && typeof obj === 'object') {
    for (const [k, v] of Object.entries(obj as Record<string, unknown>)) {
      for (const [ck, cv] of flatten(v, prefix ? `${prefix}.${k}` : k)) {
        out.set(ck, cv);
      }
    }
  }
  return out;
}

function placeholders(value: string): string[] {
  return [...value.matchAll(/\{\{\s*(\w+)\s*\}\}/g)].map((m) => m[1] ?? '').sort();
}

function listSourceFiles(): string[] {
  const files: string[] = [];
  for (const dir of NON_SPEC_SOURCE_DIRS) {
    for (const name of readdirSync(join(FEATURES_DIR, dir))) {
      if (name.endsWith('.ts') && !name.endsWith('.spec.ts') && !name.endsWith('.d.ts')) {
        files.push(`${dir}/${name}`);
      }
    }
  }
  return files;
}

describe('QA T-021 static audit (AC-109, AC-110, AC-112)', () => {
  describe('AC-110: zero hardcoded UI strings in templates', () => {
    for (const file of COMPONENT_FILES) {
      it(`${file}: template text nodes and static attributes contain no literal words`, () => {
        const template = extractTemplate(read(file));

        // Static a11y/UI attributes must be bound to translations, never literal.
        const staticAttrs = [
          ...template.matchAll(/(?<![[\w.-])(placeholder|aria-label|title|alt|label)="([^"]*)"/g),
        ];
        const literalAttrs = staticAttrs.filter(([, , value]) => /[A-Za-z\u0590-\u05FF]/.test(value ?? ''));
        expect(literalAttrs.map((m) => m[0])).toEqual([]);

        // Text nodes: strip interpolations + control-flow + tags, then no letters may remain.
        const textOnly = template
          .replace(/\{\{[\s\S]*?\}\}/g, ' ')
          .replace(/@(?:if|for|else if|switch|case)\s*\([^{]*\)\s*\{/g, ' ')
          .replace(/@else\s*\{/g, ' ')
          .replace(/<[^>]*>/g, '\u0000')
          .split('\u0000')
          .map((chunk) => chunk.replace(/&[a-z]+;/g, ' ').replace(/[{}]/g, ' ').trim())
          .filter((chunk) => chunk.length > 0);
        const wordy = textOnly.filter((chunk) => /[A-Za-z\u0590-\u05FF]/.test(chunk));
        expect(wordy).toEqual([]);
      });
    }

    it('TS sources never embed user-facing English sentences outside i18n catalogs', () => {
      const offenders: string[] = [];
      for (const file of listSourceFiles()) {
        if (file.endsWith('legal-content.ts')) {
          continue; // bilingual legal corpus lives there by design (AC-50/AC-98)
        }
        const source = read(file);
        const withoutTemplateAndStyles = source
          .replace(/template:\s*`[\s\S]*?`,\s*styles/, 'styles')
          .replace(/styles:\s*\[\s*`[\s\S]*?`,?\s*\]/, '')
          .replace(/\/\*[\s\S]*?\*\//g, '')
          .replace(/\/\/.*$/gm, '');
        for (const m of withoutTemplateAndStyles.matchAll(/'([^'\n]{12,})'/g)) {
          const literal = m[1] ?? '';
          const looksLikeSentence = /^[A-Z][a-z]+(\s+[A-Za-z,.!?'-]+){2,}/.test(literal);
          if (looksLikeSentence || /[\u0590-\u05FF]/.test(literal)) {
            offenders.push(`${file}: ${literal}`);
          }
        }
      }
      expect(offenders).toEqual([]);
    });
  });

  describe('AC-110: catalog parity for assets/i18n/auth', () => {
    const he = flatten(JSON.parse(readFileSync(join(I18N_DIR, 'he.json'), 'utf8')));
    const en = flatten(JSON.parse(readFileSync(join(I18N_DIR, 'en.json'), 'utf8')));

    it('has identical key sets', () => {
      expect([...he.keys()].sort()).toEqual([...en.keys()].sort());
      expect(he.size).toBeGreaterThan(50);
    });

    it('has identical {{placeholder}} sets for every key and no empty values', () => {
      for (const [key, enValue] of en) {
        const heValue = he.get(key) ?? '';
        expect(heValue.trim().length, `he.${key} empty`).toBeGreaterThan(0);
        expect(enValue.trim().length, `en.${key} empty`).toBeGreaterThan(0);
        expect(placeholders(heValue), `placeholders ${key}`).toEqual(placeholders(enValue));
      }
    });

    it('Hebrew values are actually translated (contain Hebrew letters) except language-neutral tokens', () => {
      const allowedNeutral = new Set(['notFound.code', 'register.emailPlaceholder']); // numeric / email-format examples
      const untranslated = [...he.entries()]
        .filter(([key, value]) => !allowedNeutral.has(key) && !/[\u0590-\u05FF]/.test(value))
        .map(([key, value]) => `${key}=${value}`);
      expect(untranslated).toEqual([]);
    });

    it('English values contain no Hebrew letters (no catalog cross-contamination)', () => {
      const contaminated = [...en.entries()]
        .filter(([, value]) => /[\u0590-\u05FF]/.test(value))
        .map(([key]) => key);
      expect(contaminated).toEqual([]);
    });
  });

  describe('AC-110: every translation key referenced in T-021 sources resolves in he AND en', () => {
    let i18n: I18nService;

    beforeEach(() => {
      localStorage.clear();
      i18n = TestBed.inject(I18nService);
      registerAuthI18nScope(i18n);
    });

    it('resolves all literal auth.* / shared.* keys', () => {
      const keys = new Set<string>();
      for (const file of listSourceFiles()) {
        const source = read(file);
        for (const m of source.matchAll(/'((?:auth|shared)\.[A-Za-z0-9_.]+)'/g)) {
          const key = m[1] ?? '';
          // skip scope identifiers/sentinels that are not catalog keys
          if (!key.endsWith('.')) {
            keys.add(key);
          }
        }
        for (const m of source.matchAll(/labelKey="((?:auth|shared)\.[A-Za-z0-9_.]+)"/g)) {
          keys.add(m[1] ?? '');
        }
      }
      expect(keys.size).toBeGreaterThan(40);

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
  });

  describe('AC-112: CSS logical properties & style budget', () => {
    const PHYSICAL =
      /(?<![-\w])(?:margin-(?:left|right)|padding-(?:left|right)|border-(?:left|right)(?:-\w+)?|left|right|float)\s*:|text-align\s*:\s*(?:left|right)/;

    for (const file of COMPONENT_FILES) {
      it(`${file}: no physical left/right CSS and style block < 4096 bytes`, () => {
        const styles = extractStyles(read(file));
        expect(styles.length).toBeGreaterThan(200);
        expect(Buffer.byteLength(styles, 'utf8')).toBeLessThan(4096);

        const offenders = styles
          .split(/[;{}]/)
          .map((d) => d.trim())
          .filter((d) => d.length > 0 && PHYSICAL.test(`${d};`));
        expect(offenders).toEqual([]);
      });

      it(`${file}: no mixed-direction 4-value shorthands that would not flip in RTL`, () => {
        const styles = extractStyles(read(file));
        const fourValue = [...styles.matchAll(/(?<![-\w])(?:margin|padding)\s*:\s*([^;]+);/g)].filter(
          (m) => (m[1] ?? '').trim().split(/\s+/).length >= 4 && !(m[1] ?? '').includes('var('),
        );
        expect(fourValue.map((m) => m[0])).toEqual([]);
      });
    }

    it('templates avoid hardcoded physical direction utility attributes', () => {
      for (const file of COMPONENT_FILES) {
        const template = extractTemplate(read(file));
        expect(template, file).not.toMatch(/style="[^"]*(?:left|right)\s*:/);
        expect(template, file).not.toMatch(/\bdir="(?:ltr|rtl)"/);
      }
    });
  });
});
