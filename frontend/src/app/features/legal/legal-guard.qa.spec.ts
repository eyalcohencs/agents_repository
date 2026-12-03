import { execFileSync } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { Location } from '@angular/common';
import { TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { RouterTestingHarness } from '@angular/router/testing';
import { afterAll, beforeEach, describe, expect, it } from 'vitest';
import { I18nService } from '../../core/i18n';
import { NOT_FOUND_ROUTES } from '../not-found/not-found.routes';
import {
  EXPECTED_LEGAL_SECTION_COUNT,
  LEGAL_CONTENT,
  LEGAL_CONTENT_IS_PLACEHOLDER,
} from './legal-content';
import { LEGAL_ROUTES } from './legal.routes';

/**
 * Independent QA for AC-50, AC-51, AC-98 (+AC-109/110 on these public pages).
 * The CLI guard is exercised as a real subprocess against temp legal-content.ts variants
 * so exit codes (not just the pure function) are verified.
 */
const SCRIPT = resolve(dirname(fileURLToPath(import.meta.url)), 'verify-legal-content.mjs');
const tmp = mkdtempSync(join(tmpdir(), 'ot-legal-qa-'));
afterAll(() => rmSync(tmp, { recursive: true, force: true }));

interface FixtureOpts {
  flag?: 'true' | 'false' | 'missing';
  heCount?: number;
  enCount?: number;
  heBody?: (i: number) => string;
  enBody?: (i: number) => string;
  heIntro?: string;
  enIntro?: string;
  enTitle?: string;
}

function fixture(o: FixtureOpts = {}): string {
  const sections = (n: number, lang: 'he' | 'en', body: (i: number) => string) =>
    Array.from(
      { length: n },
      (_, i) =>
        `{ id: 's${i + 1}', number: ${i + 1}, title: '${lang} title ${i + 1}', body: '${body(i + 1)}' }`,
    ).join(',\n');
  const flag =
    o.flag === 'missing' ? '' : `export const LEGAL_CONTENT_IS_PLACEHOLDER = ${o.flag ?? 'false'};`;
  return `${flag}
export const LEGAL_CONTENT: Record<string, unknown> = {
  he: {
    language: 'he',
    title: 'מדיניות פרטיות',
    intro: '${o.heIntro ?? 'מבוא מאושר'}',
    sections: [${sections(o.heCount ?? 9, 'he', o.heBody ?? ((i) => `גוף מאושר ${i}`))}],
  },
  en: {
    language: 'en',
    title: '${o.enTitle ?? 'Privacy Policy'}',
    intro: '${o.enIntro ?? 'Approved intro'}',
    sections: [${sections(o.enCount ?? 9, 'en', o.enBody ?? ((i) => `Approved body ${i}`))}],
  },
};
`;
}

let counter = 0;
function run(source: string | null): { code: number; out: string } {
  const args = [SCRIPT];
  if (source !== null) {
    const file = join(tmp, `legal-${counter++}.ts`);
    writeFileSync(file, source);
    args.push(file);
  } else {
    args.push(join(tmp, 'does-not-exist.ts'));
  }
  try {
    const out = execFileSync(process.execPath, args, { stdio: 'pipe' }).toString();
    return { code: 0, out };
  } catch (e) {
    const err = e as { status?: number; stderr?: Buffer; stdout?: Buffer };
    return { code: err.status ?? -1, out: `${err.stdout?.toString() ?? ''}${err.stderr?.toString() ?? ''}` };
  }
}

describe('QA AC-98: verify-legal-content.mjs CLI exit codes', () => {
  it('passes (exit 0) on clean approved bilingual 9-section copy', () => {
    const r = run(fixture());
    expect(r.code).toBe(0);
    expect(r.out).toContain('AC-98 PASS');
  });

  it('passes with more than 9 non-empty sections (>= 9)', () => {
    expect(run(fixture({ heCount: 10, enCount: 10 })).code).toBe(0);
  });

  it('fails (non-zero) when the placeholder flag is still true even if copy is clean', () => {
    expect(run(fixture({ flag: 'true' })).code).not.toBe(0);
  });

  it('fails when the placeholder flag constant is missing/renamed', () => {
    expect(run(fixture({ flag: 'missing' })).code).not.toBe(0);
  });

  it.each([
    ['PLACEHOLDER_LEGAL_COPY'],
    ['placeholder_legal_copy'],
    ['TODO_LEGAL_REVIEW'],
    ['Lorem Ipsum dolor'],
    ['נוסח_משפטי_זמני'],
  ])('fails when ONLY English section body contains sentinel %s', (marker) => {
    const r = run(fixture({ enBody: (i) => (i === 5 ? `Approved ${marker}` : `Approved body ${i}`) }));
    expect(r.code).not.toBe(0);
    expect(r.out).toContain('"en"');
    expect(r.out).not.toContain('Language "he" contains');
  });

  it.each([['PLACEHOLDER_LEGAL_COPY'], ['נוסח_משפטי_זמני']])(
    'fails when ONLY Hebrew section body contains sentinel %s',
    (marker) => {
      const r = run(fixture({ heBody: (i) => (i === 9 ? `מאושר ${marker}` : `גוף מאושר ${i}`) }));
      expect(r.code).not.toBe(0);
      expect(r.out).toContain('"he"');
      expect(r.out).not.toContain('Language "en" contains');
    },
  );

  it('fails when sentinel hides only in the intro or title (not a section)', () => {
    expect(run(fixture({ enIntro: '[PLACEHOLDER_LEGAL_COPY] intro' })).code).not.toBe(0);
    expect(run(fixture({ heIntro: '[נוסח_משפטי_זמני] מבוא' })).code).not.toBe(0);
    expect(run(fixture({ enTitle: 'TODO_LEGAL_REVIEW Privacy' })).code).not.toBe(0);
  }, 15_000);

  it('fails when either language has fewer than 9 sections (8 he, 8 en, 0 en)', () => {
    expect(run(fixture({ heCount: 8 })).code).not.toBe(0);
    expect(run(fixture({ enCount: 8 })).code).not.toBe(0);
    expect(run(fixture({ enCount: 0 })).code).not.toBe(0);
  }, 15_000);

  it('fails when a section has an empty/whitespace-only body (9 present but not all non-empty)', () => {
    expect(run(fixture({ enBody: (i) => (i === 3 ? '   ' : `Approved body ${i}`) })).code).not.toBe(0);
    expect(run(fixture({ heBody: (i) => (i === 1 ? '' : `גוף ${i}`) })).code).not.toBe(0);
  }, 15_000);

  it('fails on unreadable / missing file (never silently passes)', () => {
    expect(run(null).code).not.toBe(0);
  });

  it('fails on empty file and on content without LEGAL_CONTENT', () => {
    expect(run('').code).not.toBe(0);
    expect(run('export const LEGAL_CONTENT_IS_PLACEHOLDER = false;').code).not.toBe(0);
  });

  it('fails for the shipped dev legal-content.ts (exit 1) until approved copy lands', () => {
    const real = execFileSyncSafe([SCRIPT]);
    expect(LEGAL_CONTENT_IS_PLACEHOLDER).toBe(true);
    expect(real.code).toBe(1);
    expect(real.out).toContain('AC-98 FAIL');
    expect(real.out).toContain('"he"');
    expect(real.out).toContain('"en"');
  });
});

function execFileSyncSafe(args: string[]): { code: number; out: string } {
  try {
    return { code: 0, out: execFileSync(process.execPath, args, { stdio: 'pipe' }).toString() };
  } catch (e) {
    const err = e as { status?: number; stderr?: Buffer; stdout?: Buffer };
    return { code: err.status ?? -1, out: `${err.stdout?.toString() ?? ''}${err.stderr?.toString() ?? ''}` };
  }
}

describe('QA AC-50 / AC-98 shipped legal content structure', () => {
  it('he and en each have exactly 9 sections, same ids/numbering in the same order, non-empty title+body', () => {
    expect(EXPECTED_LEGAL_SECTION_COUNT).toBe(9);
    const he = LEGAL_CONTENT.he.sections;
    const en = LEGAL_CONTENT.en.sections;
    expect(he.length).toBe(9);
    expect(en.length).toBe(9);
    expect(he.map((s) => s.id)).toEqual(en.map((s) => s.id));
    expect(he.map((s) => s.number)).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9]);
    for (const s of [...he, ...en]) {
      expect(s.title.trim().length).toBeGreaterThan(0);
      expect(s.body.trim().length).toBeGreaterThan(0);
    }
    expect(he.every((s) => /[\u0590-\u05FF]/.test(s.title))).toBe(true);
    expect(en.some((s) => /[\u0590-\u05FF]/.test(s.title))).toBe(false);
  });
});

describe('QA AC-50 / AC-51 routed rendering (direct URL + refresh semantics)', () => {
  beforeEach(() => {
    localStorage.clear();
    document.documentElement.removeAttribute('lang');
    document.documentElement.removeAttribute('dir');
  });

  async function openLegal(lang: 'he' | 'en'): Promise<{ root: HTMLElement; harness: RouterTestingHarness }> {
    TestBed.resetTestingModule();
    TestBed.configureTestingModule({
      providers: [
        provideRouter([
          { path: 'privacy-and-terms-of-use', children: LEGAL_ROUTES },
          { path: 'login', children: [] },
        ]),
      ],
    });
    TestBed.inject(I18nService).setLanguage(lang, { syncServer: false, broadcast: false });
    const harness = await RouterTestingHarness.create();
    await harness.navigateByUrl('/privacy-and-terms-of-use');
    harness.detectChanges();
    return { root: harness.routeNativeElement as HTMLElement, harness };
  }

  it.each(['he', 'en'] as const)(
    'AC-50: fresh load of /privacy-and-terms-of-use in %s renders all 9 sections, no raw keys, no auth/guard dependency',
    async (lang) => {
      const { root } = await openLegal(lang);
      expect(root.querySelectorAll('[data-testid="legal-section-item"]').length).toBe(9);
      expect(root.textContent).not.toMatch(/\bauth\.legal\./);
      expect(root.querySelector('[data-testid="legal-title"]')?.textContent?.trim()).toBe(
        LEGAL_CONTENT[lang].title,
      );
      expect(document.documentElement.getAttribute('dir')).toBe(lang === 'he' ? 'rtl' : 'ltr');
    },
  );

  it('AC-50: both back-to-login links navigate to /login', async () => {
    const { root, harness } = await openLegal('en');
    const links = Array.from(root.querySelectorAll<HTMLAnchorElement>('a[href="/login"]'));
    expect(links.length).toBeGreaterThanOrEqual(1);
    expect(root.querySelector('[data-testid="legal-back-to-login"]')?.getAttribute('href')).toBe('/login');
    (root.querySelector('[data-testid="legal-back-to-login"]') as HTMLAnchorElement).click();
    await harness.fixture.whenStable();
    expect(TestBed.inject(Location).path()).toBe('/login');
  });

  it('AC-109: flipping language on the legal page swaps the whole document content without reload', async () => {
    const { root, harness } = await openLegal('he');
    const heTitle = root.querySelector('[data-testid="legal-title"]')?.textContent?.trim();
    TestBed.inject(I18nService).setLanguage('en', { syncServer: false, broadcast: false });
    harness.detectChanges();
    const enTitle = root.querySelector('[data-testid="legal-title"]')?.textContent?.trim();
    expect(heTitle).toBe(LEGAL_CONTENT.he.title);
    expect(enTitle).toBe(LEGAL_CONTENT.en.title);
    expect(root.querySelectorAll('[data-testid="legal-section-item"]').length).toBe(9);
  });

  it.each(['en', 'he'] as const)(
    'AC-51: unknown URL renders localized not-found page (%s) and the return link targets "/"',
    async (lang) => {
      TestBed.resetTestingModule();
      TestBed.configureTestingModule({
        providers: [
          provideRouter([
            { path: '', children: [] },
            { path: '**', children: NOT_FOUND_ROUTES },
          ]),
        ],
      });
      TestBed.inject(I18nService).setLanguage(lang, { syncServer: false, broadcast: false });
      const harness = await RouterTestingHarness.create();
      await harness.navigateByUrl('/non-existent-route/deep/path');
      harness.detectChanges();
      const root = harness.routeNativeElement as HTMLElement;
      const title = root.querySelector('[data-testid="not-found-title"]')?.textContent?.trim();
      if (lang === 'en') {
        expect(title).toBe('Page not found!');
      } else {
        expect(title).toMatch(/[\u0590-\u05FF]/);
      }
      expect(root.textContent).not.toMatch(/\bauth\.notFound\./);
      const link = root.querySelector('[data-testid="not-found-home-link"]') as HTMLAnchorElement;
      expect(link.getAttribute('href')).toBe('/');
      link.click();
      await harness.fixture.whenStable();
      expect(TestBed.inject(Location).path()).toBe('');
    },
  );
});
