import { readFileSync, readdirSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { TestBed } from '@angular/core/testing';
import { beforeEach, describe, expect, it } from 'vitest';
import { I18nService } from '../../core/i18n';
import { registerUploadI18nScope } from '../upload/upload-i18n';

/**
 * Static audit for T-023 (AC-109, AC-110, AC-112):
 *  - zero hardcoded UI strings in templates or TS sources,
 *  - every referenced upload.* and shared.* key resolves in both he and en,
 *  - CSS logical properties only (no physical left/right declarations or 4-value shorthands),
 *  - inline styles remain within angular.json 4kB component style warning budget.
 */
const MY_TRACKS_DIR = dirname(fileURLToPath(import.meta.url));
const UPLOAD_DIR = resolve(MY_TRACKS_DIR, '..', 'upload');

const COMPONENT_PATHS = [
  join(UPLOAD_DIR, 'upload-modal.component.ts'),
  join(MY_TRACKS_DIR, 'my-tracks-page.component.ts'),
];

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

function listNonSpecTsFiles(dir: string): string[] {
  return readdirSync(dir)
    .filter((name) => name.endsWith('.ts') && !name.endsWith('.spec.ts') && !name.endsWith('.d.ts'))
    .map((name) => join(dir, name));
}

describe('T-023 static audit (AC-109, AC-110, AC-112)', () => {
  describe('AC-110: zero hardcoded UI strings in templates and TS sources', () => {
    for (const filePath of COMPONENT_PATHS) {
      it(`${filePath.split('/').pop()}: template text nodes and static a11y attributes contain no literal words`, () => {
        const template = extractTemplate(readFileSync(filePath, 'utf8'));

        const staticAttrs = [
          ...template.matchAll(/(?<![[\w.-])(placeholder|aria-label|title|alt|label)="([^"]*)"/g),
        ];
        const literalAttrs = staticAttrs.filter(([, , value]) =>
          /[A-Za-z\u0590-\u05FF]/.test(value ?? ''),
        );
        expect(literalAttrs.map((m) => m[0])).toEqual([]);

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

    it('TS sources contain no embedded English/Hebrew sentences outside i18n catalogs', () => {
      const offenders: string[] = [];
      for (const filePath of [
        ...listNonSpecTsFiles(UPLOAD_DIR),
        ...listNonSpecTsFiles(MY_TRACKS_DIR),
      ]) {
        const source = readFileSync(filePath, 'utf8');
        const stripped = source
          .replace(/template:\s*`[\s\S]*?`,\s*styles/, 'styles')
          .replace(/styles:\s*\[\s*`[\s\S]*?`,?\s*\]/, '')
          .replace(/\/\*[\s\S]*?\*\//g, '')
          .replace(/\/\/.*$/gm, '');
        for (const m of stripped.matchAll(/'([^'\n]{12,})'/g)) {
          const literal = m[1] ?? '';
          const looksLikeSentence = /^[A-Z][a-z]+(\s+[A-Za-z,.!?'-]+){2,}/.test(literal);
          if (looksLikeSentence || /[\u0590-\u05FF]/.test(literal)) {
            offenders.push(`${filePath.split('/').pop()}: ${literal}`);
          }
        }
      }
      expect(offenders).toEqual([]);
    });
  });

  describe('AC-110: every referenced upload.* and shared.* key resolves in he and en', () => {
    let i18n: I18nService;

    beforeEach(() => {
      localStorage.clear();
      i18n = TestBed.inject(I18nService);
      registerUploadI18nScope(i18n);
    });

    it('resolves all referenced upload.* and shared.* keys in both languages', () => {
      const keys = new Set<string>();
      for (const filePath of [
        ...listNonSpecTsFiles(UPLOAD_DIR),
        ...listNonSpecTsFiles(MY_TRACKS_DIR),
      ]) {
        const source = readFileSync(filePath, 'utf8');
        for (const m of source.matchAll(/'((?:upload|shared)\.[A-Za-z0-9_.]+)'/g)) {
          const key = m[1] ?? '';
          if (!key.endsWith('.')) {
            keys.add(key);
          }
        }
        for (const m of source.matchAll(
          /(?:titleKey|descriptionKey|labelKey)="((?:upload|shared)\.[A-Za-z0-9_.]+)"/g,
        )) {
          keys.add(m[1] ?? '');
        }
      }
      expect(keys.size).toBeGreaterThan(25);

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

  describe('AC-112: CSS logical properties only and component style budget', () => {
    const PHYSICAL =
      /(?<![-\w])(?:margin-(?:left|right)|padding-(?:left|right)|border-(?:left|right)(?:-\w+)?|left|right|float)\s*:|text-align\s*:\s*(?:left|right)/;

    for (const filePath of COMPONENT_PATHS) {
      it(`${filePath.split('/').pop()}: uses zero physical left/right CSS, zero 4-value directional shorthands, and fits style budget`, () => {
        const styles = extractStyles(readFileSync(filePath, 'utf8'));
        expect(styles.length).toBeGreaterThan(200);
        expect(Buffer.byteLength(styles, 'utf8')).toBeLessThan(4096);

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

    it('restricts dir="ltr" strictly to <bdi> filename isolation elements', () => {
      for (const filePath of COMPONENT_PATHS) {
        const template = extractTemplate(readFileSync(filePath, 'utf8'));
        const withoutBdi = template.replace(/<bdi\s+dir="ltr"/g, '<bdi');
        expect(withoutBdi, filePath).not.toMatch(/\bdir="(?:ltr|rtl)"/);
        expect(template, filePath).not.toMatch(/style="[^"]*(?:left|right)\s*:/);
      }
    });
  });
});
