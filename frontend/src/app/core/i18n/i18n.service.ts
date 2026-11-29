import { DOCUMENT } from '@angular/common';
import { Injectable, computed, inject, signal } from '@angular/core';
import { BehaviorSubject, type Observable } from 'rxjs';
import enSharedCatalog from '../../../assets/i18n/shared/en.json';
import heSharedCatalog from '../../../assets/i18n/shared/he.json';
import {
  DEFAULT_LANGUAGE,
  LANGUAGE_DIRECTION_MAP,
  LANGUAGE_STORAGE_KEY,
  type I18nScope,
  type SupportedLanguage,
  type TextDirection,
} from '../../shared/contracts';

export interface TranslationCatalog {
  readonly [key: string]: string | TranslationCatalog;
}

export type TranslationParams = Readonly<Record<string, string | number | null | undefined>>;

export interface SetLanguageOptions {
  readonly syncServer?: boolean;
  readonly broadcast?: boolean;
  readonly persistStorage?: boolean;
}

export type LanguageSyncHandler = (
  language: SupportedLanguage,
  options: { readonly syncServer: boolean; readonly broadcast: boolean },
) => void;

const SUPPORTED_LANGUAGES: readonly SupportedLanguage[] = ['he', 'en'];

function isSupportedLanguage(value: unknown): value is SupportedLanguage {
  return typeof value === 'string' && (SUPPORTED_LANGUAGES as readonly string[]).includes(value);
}

@Injectable({ providedIn: 'root' })
export class I18nService {
  private readonly document = inject(DOCUMENT);
  private readonly scopes = new Map<string, Record<SupportedLanguage, TranslationCatalog>>();
  private readonly languageSignal = signal<SupportedLanguage>(this.readStoredLanguage());
  private readonly catalogVersionSignal = signal(0);
  private readonly languageSubject = new BehaviorSubject<SupportedLanguage>(this.languageSignal());
  private readonly directionSubject = new BehaviorSubject<TextDirection>(
    LANGUAGE_DIRECTION_MAP[this.languageSignal()],
  );
  private syncHandler: LanguageSyncHandler | null = null;

  readonly language = this.languageSignal.asReadonly();
  readonly direction = computed<TextDirection>(
    () => LANGUAGE_DIRECTION_MAP[this.languageSignal()],
  );
  readonly catalogVersion = this.catalogVersionSignal.asReadonly();
  readonly language$: Observable<SupportedLanguage> = this.languageSubject.asObservable();
  readonly direction$: Observable<TextDirection> = this.directionSubject.asObservable();

  constructor() {
    this.registerScope('shared', {
      he: heSharedCatalog as TranslationCatalog,
      en: enSharedCatalog as TranslationCatalog,
    });
    this.applyDocumentAttributes(this.languageSignal());
  }

  registerScope(
    scope: I18nScope | string,
    catalogs: Readonly<Record<SupportedLanguage, TranslationCatalog>>,
  ): void {
    this.scopes.set(scope, {
      he: catalogs.he,
      en: catalogs.en,
    });
    this.catalogVersionSignal.update((version) => version + 1);
  }

  setLanguageSyncHandler(handler: LanguageSyncHandler | null): void {
    this.syncHandler = handler;
  }

  setLanguage(language: SupportedLanguage, options?: SetLanguageOptions): void {
    if (!isSupportedLanguage(language)) {
      return;
    }

    const syncServer = options?.syncServer ?? true;
    const broadcast = options?.broadcast ?? true;
    const persistStorage = options?.persistStorage ?? true;
    const previous = this.languageSignal();

    if (persistStorage) {
      this.writeStoredLanguage(language);
    }

    if (previous !== language) {
      this.languageSignal.set(language);
      this.languageSubject.next(language);
      this.directionSubject.next(LANGUAGE_DIRECTION_MAP[language]);
    }

    this.applyDocumentAttributes(language);

    if (previous !== language && this.syncHandler && (syncServer || broadcast)) {
      this.syncHandler(language, { syncServer, broadcast });
    }
  }

  toggleLanguage(): void {
    const next: SupportedLanguage = this.languageSignal() === 'he' ? 'en' : 'he';
    this.setLanguage(next);
  }

  translate(key: string, params?: TranslationParams, languageOverride?: SupportedLanguage): string {
    const activeLanguage = languageOverride ?? this.languageSignal();
    const raw = this.lookupRawValue(key, activeLanguage);
    if (raw === null) {
      return key;
    }
    return this.interpolate(raw, params);
  }

  hasKey(key: string, languageOverride?: SupportedLanguage): boolean {
    const activeLanguage = languageOverride ?? this.languageSignal();
    return this.lookupRawValue(key, activeLanguage) !== null;
  }

  getDirectionFor(language: SupportedLanguage): TextDirection {
    return LANGUAGE_DIRECTION_MAP[language];
  }

  private lookupRawValue(key: string, language: SupportedLanguage): string | null {
    const segments = key.split('.').filter((segment) => segment.length > 0);
    if (segments.length < 2) {
      return null;
    }

    const [scopeName, ...path] = segments;
    const resolved = this.resolveInScope(scopeName, path, language);
    if (resolved !== null) {
      return resolved;
    }

    // Fallback for upload.rejections.<CODE> before the upload feature scope is registered.
    if (scopeName === 'upload' && path[0] === 'rejections') {
      return this.resolveInScope('shared', path, language);
    }

    return null;
  }

  private resolveInScope(
    scopeName: string,
    path: readonly string[],
    language: SupportedLanguage,
  ): string | null {
    const scopeCatalogs = this.scopes.get(scopeName);
    if (!scopeCatalogs) {
      return null;
    }

    let cursor: string | TranslationCatalog | undefined = scopeCatalogs[language];
    for (const segment of path) {
      if (cursor === null || typeof cursor !== 'object') {
        return null;
      }
      cursor = cursor[segment];
    }

    return typeof cursor === 'string' ? cursor : null;
  }

  private interpolate(template: string, params?: TranslationParams): string {
    if (!params) {
      return template;
    }
    return template.replace(/\{\{\s*([a-zA-Z0-9_]+)\s*\}\}/g, (match, token: string) => {
      const value = params[token];
      if (value === undefined || value === null) {
        return match;
      }
      return String(value);
    });
  }

  private applyDocumentAttributes(language: SupportedLanguage): void {
    const root = this.document?.documentElement;
    if (!root) {
      return;
    }
    const direction = LANGUAGE_DIRECTION_MAP[language];
    root.setAttribute('lang', language);
    root.setAttribute('dir', direction);
  }

  private readStoredLanguage(): SupportedLanguage {
    try {
      const stored = this.document?.defaultView?.localStorage?.getItem(LANGUAGE_STORAGE_KEY);
      if (isSupportedLanguage(stored)) {
        return stored;
      }
    } catch {
      // Ignore storage access restrictions (e.g., private browsing).
    }
    return DEFAULT_LANGUAGE;
  }

  private writeStoredLanguage(language: SupportedLanguage): void {
    try {
      this.document?.defaultView?.localStorage?.setItem(LANGUAGE_STORAGE_KEY, language);
    } catch {
      // Ignore storage access restrictions.
    }
  }
}
