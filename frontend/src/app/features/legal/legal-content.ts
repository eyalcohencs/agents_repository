import type { SupportedLanguage } from '../../shared/contracts';

export interface LegalSection {
  readonly id: string;
  readonly number: number;
  readonly title: string;
  readonly body: string;
}

export interface LegalDocument {
  readonly language: SupportedLanguage;
  readonly title: string;
  readonly intro: string;
  readonly sections: readonly LegalSection[];
}

export const EXPECTED_LEGAL_SECTION_COUNT = 9;

/**
 * Production gate flag (AC-98): MUST remain `true` until legal-approved
 * 9-section Hebrew (`he`) and English (`en`) copy is supplied in T-029.
 */
export const LEGAL_CONTENT_IS_PLACEHOLDER = true;

export const PLACEHOLDER_SENTINEL_MARKERS: readonly string[] = [
  'PLACEHOLDER_LEGAL_COPY',
  'TODO_LEGAL_REVIEW',
  'נוסח_משפטי_זמני',
  'lorem ipsum',
];

const SUPPORTED_LEGAL_LANGUAGES: readonly SupportedLanguage[] = ['he', 'en'];

/**
 * Development placeholder 9-section bilingual Privacy & Terms content covering
 * all FR-016 topics. Replaced with product-approved bilingual copy in T-029.
 */
export const LEGAL_CONTENT: Readonly<Record<SupportedLanguage, LegalDocument>> = {
  he: {
    language: 'he',
    title: 'מדיניות פרטיות ותנאי שימוש',
    intro:
      '[נוסח_משפטי_זמני] מסמך זה מרכז את תנאי השימוש ומדיניות הפרטיות הזמניים של OnTrack לצורכי פיתוח ובדיקה בלבד, ויש להחליפו בנוסח מאושר לפני עלייה לייצור.',
    sections: [
      {
        id: 'acceptance',
        number: 1,
        title: 'קבלת התנאים והיקף השירות',
        body: '[נוסח_משפטי_זמני] הרשמה או שימוש במערכת OnTrack מהווים הסכמה לתנאי שימוש אלה ולמדיניות הפרטיות. השירות מספק כלי תכנון ושיתוף מסלולי שטח לקהילת משתמשי 4x4.',
      },
      {
        id: 'user-responsibilities',
        number: 2,
        title: 'אחריות המשתמש',
        body: '[נוסח_משפטי_זמני] המשתמש אחראי לשמירת סודיות פרטי החשבון, לנכונות הקבצים המועלים ולשימוש חוקי ובטוח במידע המוצג במערכת.',
      },
      {
        id: 'road-conditions',
        number: 3,
        title: 'אימות תנאי דרך ושטח',
        body: '[נוסח_משפטי_זמני] תנאי שטח, מזג אוויר, חסימות, שטחי אש ושמורות טבע משתנים תדיר. על הנהג לאמת בשטח את עבירות הציר והיתרי הכניסה לפני ובעת הנסיעה.',
      },
      {
        id: 'safety-liability',
        number: 4,
        title: 'הסתייגויות בטיחות והגבלת אחריות',
        body: '[נוסח_משפטי_זמני] השימוש במסלולים, בדירוגי הקושי ובקבצי ה-GPX הוא באחריות המשתמש בלבד. מפעילי OnTrack אינם אחראים לנזקי גוף, רכוש או רכב הנגרמים מנסיעת שטח.',
      },
      {
        id: 'data-accuracy',
        number: 5,
        title: 'מגבלות דיוק הנתונים ומקטעים חיצוניים',
        body: '[נוסח_משפטי_זמני] נתוני המסלולים ודירוגי הקושי מבוססים על תרומות קהילה ומקורות חיצוניים, וייתכנו אי-דיוקים או מקטעי קישור חיצוניים שעבירותם לרכב 4x4 אינה מאומתת.',
      },
      {
        id: 'personal-information',
        number: 6,
        title: 'איסוף ושימוש במידע אישי',
        body: '[נוסח_משפטי_זמני] המערכת אוספת פרטי חשבון בסיסיים (שם, אימייל, שם משתמש והעדפת שפה) לצורך תפעול השירות, זיהוי משתמשים ותקשורת תפעולית בלבד.',
      },
      {
        id: 'cookies',
        number: 7,
        title: 'עוגיות ואחסון מקומי',
        body: '[נוסח_משפטי_זמני] OnTrack עושה שימוש בעוגיות אימות מאובטחות (HttpOnly) לניהול התחברות ובאחסון מקומי לשמירת העדפת שפה ומצב התנתקות.',
      },
      {
        id: 'user-conduct',
        number: 8,
        title: 'התנהלות משתמשים וזכויות השעיה',
        body: '[נוסח_משפטי_זמני] חל איסור על העלאת תוכן זדוני, שיבוש המערכת או מסירת מידע כוזב במכוון. המפעילים רשאים להשעות או לחסום חשבונות המפרים תנאים אלה.',
      },
      {
        id: 'changes-to-terms',
        number: 9,
        title: 'שינויים בתנאים ויצירת קשר',
        body: '[נוסח_משפטי_זמני] מפעילי השירות רשאים לעדכן תנאים אלה מעת לעת. המשך שימוש במערכת לאחר עדכון מהווה הסכמה לנוסח המעודכן.',
      },
    ],
  },
  en: {
    language: 'en',
    title: 'Privacy Policy & Terms of Use',
    intro:
      '[PLACEHOLDER_LEGAL_COPY] This document contains development placeholder Privacy Policy and Terms of Use copy for OnTrack and must be replaced with approved legal text prior to production release.',
    sections: [
      {
        id: 'acceptance',
        number: 1,
        title: 'Acceptance of Terms & Scope',
        body: '[PLACEHOLDER_LEGAL_COPY] By registering for or using OnTrack, you agree to these Terms of Use and Privacy Policy governing off-road 4x4 route planning and community track sharing.',
      },
      {
        id: 'user-responsibilities',
        number: 2,
        title: 'User Responsibilities',
        body: '[PLACEHOLDER_LEGAL_COPY] You are responsible for safeguarding your account credentials, ensuring uploaded tracks are lawful and accurate, and operating your vehicle safely.',
      },
      {
        id: 'road-conditions',
        number: 3,
        title: 'Verification of Road & Trail Conditions',
        body: '[PLACEHOLDER_LEGAL_COPY] Off-road trails, weather, closures, nature reserves, and restricted zones change frequently. You must independently verify current trail passability and legal access before and during travel.',
      },
      {
        id: 'safety-liability',
        number: 4,
        title: 'Safety & Liability Disclaimers',
        body: '[PLACEHOLDER_LEGAL_COPY] All routes, difficulty ratings, and exported GPX files are used strictly at your own risk. OnTrack operators disclaim liability for injury, property loss, or vehicle damage arising from off-road travel.',
      },
      {
        id: 'data-accuracy',
        number: 5,
        title: 'Limitations of Data Accuracy',
        body: '[PLACEHOLDER_LEGAL_COPY] Trail geometry and difficulty ratings are community-contributed and may be incomplete or outdated. External connector segments have unverified 4x4 passability.',
      },
      {
        id: 'personal-information',
        number: 6,
        title: 'Collection & Use of Personal Information',
        body: '[PLACEHOLDER_LEGAL_COPY] OnTrack collects account details (first name, last name, email address, username, and language preference) solely to authenticate users, operate the service, and send operational notices.',
      },
      {
        id: 'cookies',
        number: 7,
        title: 'Cookies & Browser Storage',
        body: '[PLACEHOLDER_LEGAL_COPY] OnTrack uses secure HttpOnly session cookies for authentication and local browser storage for UI language preferences and pending logout coordination.',
      },
      {
        id: 'user-conduct',
        number: 8,
        title: 'User Conduct & Suspension Rights',
        body: '[PLACEHOLDER_LEGAL_COPY] Malicious uploads, abuse of rate limits, scraping, or intentional submission of hazardous false data is prohibited. Operators reserve the right to suspend or deactivate violating accounts.',
      },
      {
        id: 'changes-to-terms',
        number: 9,
        title: 'Changes to Terms & Contact',
        body: '[PLACEHOLDER_LEGAL_COPY] We may update these terms periodically. Continued use of OnTrack after updates take effect constitutes acceptance of the revised Privacy Policy and Terms of Use.',
      },
    ],
  },
};

function containsPlaceholderMarker(text: string): boolean {
  const lowered = text.toLowerCase();
  return PLACEHOLDER_SENTINEL_MARKERS.some((marker) => lowered.includes(marker.toLowerCase()));
}

export function hasPlaceholderLegalContent(
  content: Readonly<Record<SupportedLanguage, LegalDocument>> = LEGAL_CONTENT,
  isPlaceholderFlag: boolean = content === LEGAL_CONTENT ? LEGAL_CONTENT_IS_PLACEHOLDER : false,
): boolean {
  if (isPlaceholderFlag) {
    return true;
  }

  for (const lang of SUPPORTED_LEGAL_LANGUAGES) {
    const doc = content[lang];
    if (!doc) {
      return true;
    }
    if (containsPlaceholderMarker(doc.title) || containsPlaceholderMarker(doc.intro)) {
      return true;
    }
    for (const section of doc.sections) {
      if (containsPlaceholderMarker(section.title) || containsPlaceholderMarker(section.body)) {
        return true;
      }
    }
  }

  return false;
}

export interface AssertLegalContentOptions {
  readonly isPlaceholderFlag?: boolean;
}

/**
 * Verifies AC-98 production readiness:
 * - Placeholder flag is `false`
 * - Zero placeholder sentinel markers exist in `he` OR `en`
 * - Both `he` and `en` provide exact 9 non-empty sections with matching IDs and sequential numbers `1..9`
 */
export function assertProductionLegalContentReady(
  content: Readonly<Record<SupportedLanguage, LegalDocument>> = LEGAL_CONTENT,
  options?: AssertLegalContentOptions,
): void {
  const errors: string[] = [];
  const placeholderFlag =
    options?.isPlaceholderFlag ?? (content === LEGAL_CONTENT ? LEGAL_CONTENT_IS_PLACEHOLDER : false);

  if (placeholderFlag) {
    errors.push('LEGAL_CONTENT_IS_PLACEHOLDER is still true.');
  }

  for (const lang of SUPPORTED_LEGAL_LANGUAGES) {
    const doc = content[lang];
    if (!doc) {
      errors.push(`Missing legal document for language "${lang}".`);
      continue;
    }
    if (!doc.title.trim()) {
      errors.push(`Legal document "${lang}" has an empty title.`);
    }
    if (!doc.intro.trim()) {
      errors.push(`Legal document "${lang}" has an empty intro.`);
    }
    if (containsPlaceholderMarker(doc.title) || containsPlaceholderMarker(doc.intro)) {
      errors.push(`Legal document "${lang}" contains placeholder copy in header/intro.`);
    }
    if (doc.sections.length !== EXPECTED_LEGAL_SECTION_COUNT) {
      errors.push(
        `Legal document "${lang}" must have exactly ${EXPECTED_LEGAL_SECTION_COUNT} sections (found ${doc.sections.length}).`,
      );
    }

    doc.sections.forEach((section, index) => {
      if (section.number !== index + 1) {
        errors.push(
          `Legal document "${lang}" section at index ${index} has number ${section.number} (expected ${index + 1}).`,
        );
      }
      if (!section.id.trim() || !section.title.trim() || !section.body.trim()) {
        errors.push(`Legal document "${lang}" section #${index + 1} has empty id, title, or body.`);
      }
      if (containsPlaceholderMarker(section.title) || containsPlaceholderMarker(section.body)) {
        errors.push(
          `Legal document "${lang}" section #${index + 1} ("${section.id}") contains placeholder copy.`,
        );
      }
    });
  }

  if (
    content.he &&
    content.en &&
    content.he.sections.length === EXPECTED_LEGAL_SECTION_COUNT &&
    content.en.sections.length === EXPECTED_LEGAL_SECTION_COUNT
  ) {
    const heIds = content.he.sections.map((section) => section.id);
    const enIds = content.en.sections.map((section) => section.id);
    if (heIds.some((id, idx) => id !== enIds[idx])) {
      errors.push('Section IDs in "he" and "en" legal documents do not match in order.');
    }
  }

  if (errors.length > 0) {
    throw new Error(`AC-98 legal content production check failed:\n- ${errors.join('\n- ')}`);
  }
}
