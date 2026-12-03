import { readFileSync, readdirSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { TestBed } from '@angular/core/testing';
import { beforeEach, describe, expect, it } from 'vitest';
import { I18nService } from '../../core/i18n';
import { registerMapI18nScope } from './map-i18n';

/**
 * Independent QA static audit for T-022 (AC-31, AC-109, AC-110, AC-112):
 *  - zero hardcoded UI strings in templates or TS sources,
 *  - 100% he/en catalog key + {{placeholder}} parity,
 *  - every referenced map.* / shared.* key resolves in both he and en,
 *  - CSS logical properties only (no physical left/right declarations),
 *  - zero route metric UI strings (AC-31).
 */
const MAP_DIR = dirname(fileURLToPath(import.meta.url));
const I18N_DIR = resolve(MAP_DIR, '..', '..', '..', 'assets', 'i18n', 'map');

const COMPONENT_FILES = [
  'track-map-page.component.ts',
  'map-search-bar.component.ts',
  'edge-rating-dialog.component.ts',
  'edge-disambiguation-dialog.component.ts',
];

function read(name: string): string {
  return readFileSync(join(MAP_DIR, name), 'utf8');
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
  return readdirSync(MAP_DIR).filter(
    (name) => name.endsWith('.ts') && !name.endsWith('.spec.ts') && !name.endsWith('.d.ts'),
  );
}

describe('QA T-022 static audit (AC-31, AC-109, AC-110, AC-112)', () => {
  describe('AC-110: zero hardcoded UI strings in templates and TS', () => {
    for (const file of COMPONENT_FILES) {
      it(`${file}: template text nodes and static a11y attributes contain no literal words`, () => {
        const template = extractTemplate(read(file));

        const staticAttrs = [
          ...template.matchAll(/(?<![[\w.-])(placeholder|aria-label|title|alt|label)="([^"]*)"/g),
        ];
        const literalAttrs = staticAttrs.filter(([, , value]) =>
          /[A-Za-z\u0590-\u05FF]/.test(value ?? ''),
        );
        expect(literalAttrs.map((m) => m[0])).toEqual([]);

        // Strip aria-hidden decorative single-letter badges (A/B), interpolations, control flow, and tags.
        const textOnly = template
          .replace(/<span[^>]*aria-hidden="true"[^>]*>[A-B]<\/span>/g, ' ')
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

    it('TS sources never embed user-facing English/Hebrew sentences outside i18n catalogs', () => {
      const offenders: string[] = [];
      for (const file of listSourceFiles()) {
        if (file === 'gpx-exporter.ts') {
          continue; // GPX XML metadata strings are standardized file format headers (AC-35)
        }
        const source = read(file);
        const stripped = source
          .replace(/template:\s*`[\s\S]*?`,\s*styles/, 'styles')
          .replace(/styles:\s*\[\s*`[\s\S]*?`,?\s*\]/, '')
          .replace(/\/\*[\s\S]*?\*\//g, '')
          .replace(/\/\/.*$/gm, '');
        for (const m of stripped.matchAll(/'([^'\n]{12,})'/g)) {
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

  describe('AC-110 & AC-31: catalog parity for assets/i18n/map and zero excluded route metrics', () => {
    const he = flatten(JSON.parse(readFileSync(join(I18N_DIR, 'he.json'), 'utf8')));
    const en = flatten(JSON.parse(readFileSync(join(I18N_DIR, 'en.json'), 'utf8')));

    it('maintains identical key sets and {{placeholder}} sets with non-empty values', () => {
      expect([...he.keys()].sort()).toEqual([...en.keys()].sort());
      expect(he.size).toBeGreaterThan(50);

      for (const [key, enVal] of en) {
        const heVal = he.get(key) ?? '';
        expect(heVal.trim().length, `he.${key}`).toBeGreaterThan(0);
        expect(enVal.trim().length, `en.${key}`).toBeGreaterThan(0);
        expect(placeholders(heVal), `placeholders ${key}`).toEqual(placeholders(enVal));
      }
    });

    it('Hebrew catalog values are translated into Hebrew; English values have no stray Hebrew outside bilingual search placeholder', () => {
      const allowedNeutralHe = new Set(['rating.effectiveValue']); // pure placeholder pattern: "{{avg}} ({{level}})"
      const untranslatedHe = [...he.entries()]
        .filter(([k, val]) => !allowedNeutralHe.has(k) && !/[\u0590-\u05FF]/.test(val))
        .map(([k, v]) => `${k}=${v}`);
      expect(untranslatedHe).toEqual([]);

      const allowedBilingualEn = new Set(['search.placeholder']);
      const strayHeInEn = [...en.entries()]
        .filter(([k, val]) => !allowedBilingualEn.has(k) && /[\u0590-\u05FF]/.test(val))
        .map(([k, v]) => `${k}=${v}`);
      expect(strayHeInEn).toEqual([]);
    });

    it('AC-31: route catalog contains no distance, duration, elevation gain, or overall route difficulty labels', () => {
      const routeKeys = [...en.entries()].filter(([k]) => k.startsWith('route.'));
      for (const [k, v] of routeKeys) {
        expect(v.toLowerCase(), k).not.toMatch(/distance|duration|elevation|overall difficulty|km\b|eta\b/);
      }
    });
  });

  describe('AC-110: every translation key referenced in features/map resolves in he AND en', () => {
    let i18n: I18nService;

    beforeEach(() => {
      localStorage.clear();
      i18n = TestBed.inject(I18nService);
      registerMapI18nScope(i18n);
    });

    it('resolves all referenced map.* and shared.* keys in both languages', () => {
      const keys = new Set<string>();
      for (const file of listSourceFiles()) {
        const source = read(file);
        for (const m of source.matchAll(/'((?:map|shared)\.[A-Za-z0-9_.]+)'/g)) {
          const key = m[1] ?? '';
          if (!key.endsWith('.')) {
            keys.add(key);
          }
        }
        for (const m of source.matchAll(/(?:titleKey|descriptionKey|labelKey)="((?:map|shared)\.[A-Za-z0-9_.]+)"/g)) {
          keys.add(m[1] ?? '');
        }
      }
      expect(keys.size).toBeGreaterThan(45);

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

  describe('AC-112: CSS logical properties only', () => {
    const PHYSICAL =
      /(?<![-\w])(?:margin-(?:left|right)|padding-(?:left|right)|border-(?:left|right)(?:-\w+)?|left|right|float)\s*:|text-align\s*:\s*(?:left|right)/;

    for (const file of COMPONENT_FILES) {
      it(`${file}: uses zero physical left/right CSS and zero 4-value directional margin/padding shorthands`, () => {
        const styles = extractStyles(read(file));
        expect(styles.length).toBeGreaterThan(200);

        const physicalMatches = styles
          .split(/[;{}]/)
          .map((d) => d.trim())
          .filter((d) => d.length > 0 && PHYSICAL.test(`${d};`));
        expect(physicalMatches).toEqual([]);

        const fourValue = [...styles.matchAll(/(?<![-\w])(?:margin|padding)\s*:\s*([^;]+);/g)].filter(
          (m) => (m[1] ?? '').trim().split(/\s+/).length >= 4 && !(m[1] ?? '').includes('var('),
        );
        expect(fourValue.map((m) => m[0])).toEqual([]);
      });
    }

    it('templates avoid hardcoded physical direction attributes', () => {
      for (const file of COMPONENT_FILES) {
        const template = extractTemplate(read(file));
        expect(template, file).not.toMatch(/style="[^"]*(?:left|right)\s*:/);
        expect(template, file).not.toMatch(/\bdir="(?:ltr|rtl)"/);
      }
    });
  });
});
