import { execFileSync } from 'node:child_process';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { I18nService } from '../../core/i18n';
import type { SupportedLanguage } from '../../shared/contracts';
import {
  EXPECTED_LEGAL_SECTION_COUNT,
  LEGAL_CONTENT,
  LEGAL_CONTENT_IS_PLACEHOLDER,
  assertProductionLegalContentReady,
  hasPlaceholderLegalContent,
  type LegalDocument,
} from './legal-content';
import { LegalPageComponent } from './legal-page.component';
import { verifyLegalContentSource } from './verify-legal-content.mjs';

function buildApprovedLegalContent(): Record<SupportedLanguage, LegalDocument> {
  const ids = [
    'acceptance',
    'user-responsibilities',
    'road-conditions',
    'safety-liability',
    'data-accuracy',
    'personal-information',
    'cookies',
    'user-conduct',
    'changes-to-terms',
  ];

  return {
    he: {
      language: 'he',
      title: 'מדיניות פרטיות ותנאי שימוש',
      intro: 'תנאי שימוש מאושרים של מערכת OnTrack.',
      sections: ids.map((id, idx) => ({
        id,
        number: idx + 1,
        title: `סעיף ${idx + 1}`,
        body: `תוכן משפטי מאושר עבור סעיף ${idx + 1}.`,
      })),
    },
    en: {
      language: 'en',
      title: 'Privacy Policy & Terms of Use',
      intro: 'Approved OnTrack Privacy Policy and Terms of Use.',
      sections: ids.map((id, idx) => ({
        id,
        number: idx + 1,
        title: `Section ${idx + 1}`,
        body: `Approved legal copy for section ${idx + 1}.`,
      })),
    },
  };
}

function buildSourceFixture(options: {
  isPlaceholderFlag: boolean;
  heCount?: number;
  enCount?: number;
  heMarker?: string;
  enMarker?: string;
}): string {
  const makeSections = (count: number, lang: 'he' | 'en', marker?: string) =>
    Array.from({ length: count }, (_, idx) => {
      const extra = idx === 0 && marker ? ` ${marker}` : '';
      return `{ id: 'sec-${idx + 1}', number: ${idx + 1}, title: '${lang} Section ${idx + 1}', body: 'Approved ${lang} text ${idx + 1}${extra}' }`;
    }).join(',\n      ');

  return `
export const LEGAL_CONTENT_IS_PLACEHOLDER = ${String(options.isPlaceholderFlag)};
export const LEGAL_CONTENT = {
  he: {
    language: 'he',
    title: 'מדיניות פרטיות ותנאי שימוש',
    intro: 'מבוא מאושר בעברית.',
    sections: [
      ${makeSections(options.heCount ?? 9, 'he', options.heMarker)}
    ],
  },
  en: {
    language: 'en',
    title: 'Privacy Policy & Terms of Use',
    intro: 'Approved English intro.',
    sections: [
      ${makeSections(options.enCount ?? 9, 'en', options.enMarker)}
    ],
  },
};
`;
}

describe('LegalPageComponent & AC-98 bilingual legal content guard (AC-50, AC-98, AC-109..AC-110)', () => {
  let i18n: I18nService;

  beforeEach(() => {
    localStorage.clear();
    document.documentElement.removeAttribute('lang');
    document.documentElement.removeAttribute('dir');

    TestBed.configureTestingModule({
      imports: [LegalPageComponent],
      providers: [provideRouter([])],
    });
    i18n = TestBed.inject(I18nService);
  });

  afterEach(() => {
    localStorage.clear();
  });

  it('AC-50 & AC-109: renders all 9 sections in Hebrew RTL by default, flips to English LTR at runtime, and links back to /login', () => {
    const fixture = TestBed.createComponent(LegalPageComponent);
    fixture.detectChanges();

    const root = fixture.nativeElement as HTMLElement;
    const article = root.querySelector('[data-testid="legal-page"]') as HTMLElement;
    expect(article.getAttribute('dir')).toBe('rtl');

    const heSections = root.querySelectorAll('[data-testid="legal-section-item"]');
    expect(heSections).toHaveLength(EXPECTED_LEGAL_SECTION_COUNT);
    expect(root.querySelector('[data-testid="legal-title"]')?.textContent?.trim()).toBe(
      LEGAL_CONTENT.he.title,
    );

    const backLinkTop = root.querySelector(
      '[data-testid="legal-back-to-login-top"]',
    ) as HTMLAnchorElement;
    const backLinkBottom = root.querySelector(
      '[data-testid="legal-back-to-login"]',
    ) as HTMLAnchorElement;
    expect(backLinkTop.getAttribute('href')).toBe('/login');
    expect(backLinkBottom.getAttribute('href')).toBe('/login');
    expect(root.querySelector('[data-testid="legal-language-selector"]')).not.toBeNull();

    // Flip to English LTR at runtime without reload
    i18n.setLanguage('en');
    fixture.detectChanges();

    expect(article.getAttribute('dir')).toBe('ltr');
    const enSections = root.querySelectorAll('[data-testid="legal-section-item"]');
    expect(enSections).toHaveLength(EXPECTED_LEGAL_SECTION_COUNT);
    expect(root.querySelector('[data-testid="legal-title"]')?.textContent?.trim()).toBe(
      LEGAL_CONTENT.en.title,
    );
    expect(backLinkBottom.textContent?.trim()).toBe('Back to login page');
  });

  it('AC-98: flags current dev placeholder copy and rejects placeholder copy in either he or en', () => {
    expect(LEGAL_CONTENT_IS_PLACEHOLDER).toBe(true);
    expect(hasPlaceholderLegalContent()).toBe(true);
    expect(() => assertProductionLegalContentReady()).toThrowError(/AC-98/);

    const approved = buildApprovedLegalContent();
    expect(hasPlaceholderLegalContent(approved)).toBe(false);
    expect(() => assertProductionLegalContentReady(approved)).not.toThrow();

    // Placeholder in Hebrew only -> fails
    const hePlaceholder = buildApprovedLegalContent();
    hePlaceholder.he = {
      ...hePlaceholder.he,
      sections: hePlaceholder.he.sections.map((section, idx) =>
        idx === 2 ? { ...section, body: '[נוסח_משפטי_זמני] טיוטה' } : section,
      ),
    };
    expect(hasPlaceholderLegalContent(hePlaceholder)).toBe(true);
    expect(() => assertProductionLegalContentReady(hePlaceholder)).toThrowError(/"he"/);

    // Placeholder in English only -> fails
    const enPlaceholder = buildApprovedLegalContent();
    enPlaceholder.en = {
      ...enPlaceholder.en,
      sections: enPlaceholder.en.sections.map((section, idx) =>
        idx === 4 ? { ...section, body: 'PLACEHOLDER_LEGAL_COPY draft' } : section,
      ),
    };
    expect(hasPlaceholderLegalContent(enPlaceholder)).toBe(true);
    expect(() => assertProductionLegalContentReady(enPlaceholder)).toThrowError(/"en"/);

    // Fewer than 9 sections -> fails
    const shortDoc = buildApprovedLegalContent();
    shortDoc.en = {
      ...shortDoc.en,
      sections: shortDoc.en.sections.slice(0, 8),
    };
    expect(() => assertProductionLegalContentReady(shortDoc)).toThrowError(/exactly 9 sections/);
  });

  it('AC-98: verify-legal-content.mjs fails on placeholder copy (he or en) or <9 sections and passes on approved bilingual 9-section copy', () => {
    // 1. Flag still true -> fails
    expect(verifyLegalContentSource(buildSourceFixture({ isPlaceholderFlag: true })).ok).toBe(
      false,
    );

    // 2. Hebrew placeholder marker -> fails
    expect(
      verifyLegalContentSource(
        buildSourceFixture({ isPlaceholderFlag: false, heMarker: 'נוסח_משפטי_זמני' }),
      ).ok,
    ).toBe(false);

    // 3. English placeholder marker -> fails
    expect(
      verifyLegalContentSource(
        buildSourceFixture({ isPlaceholderFlag: false, enMarker: 'PLACEHOLDER_LEGAL_COPY' }),
      ).ok,
    ).toBe(false);

    // 4. Fewer than 9 sections -> fails
    expect(
      verifyLegalContentSource(buildSourceFixture({ isPlaceholderFlag: false, heCount: 8 })).ok,
    ).toBe(false);
    expect(
      verifyLegalContentSource(buildSourceFixture({ isPlaceholderFlag: false, enCount: 8 })).ok,
    ).toBe(false);

    // 5. Clean approved 9-section bilingual copy -> passes
    const passResult = verifyLegalContentSource(buildSourceFixture({ isPlaceholderFlag: false }));
    expect(passResult.ok).toBe(true);
    expect(passResult.errors).toEqual([]);

    // 6. Executing the standalone Node CLI script against current dev legal-content.ts exits non-zero
    const currentDir = dirname(fileURLToPath(import.meta.url));
    const scriptPath = resolve(currentDir, 'verify-legal-content.mjs');
    let exitCode = 0;
    try {
      execFileSync(process.execPath, [scriptPath], { stdio: 'pipe' });
    } catch (err: unknown) {
      exitCode = (err as { status?: number }).status ?? 1;
    }
    expect(exitCode).not.toBe(0);
  });
});
