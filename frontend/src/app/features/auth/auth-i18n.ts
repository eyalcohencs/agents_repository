import { type EnvironmentProviders, inject, provideEnvironmentInitializer } from '@angular/core';
import enAuthCatalog from '../../../assets/i18n/auth/en.json';
import heAuthCatalog from '../../../assets/i18n/auth/he.json';
import { I18nService, type TranslationCatalog } from '../../core/i18n';

export const AUTH_I18N_SCOPE = 'auth' as const;

const SENTINEL_KEY = 'auth.login.title';

/**
 * Registers the `auth` i18n scope (`he` + `en`) idempotently on the given `I18nService`.
 * Safe to invoke from both route environment initializers and standalone component constructors.
 */
export function registerAuthI18nScope(i18n: I18nService): void {
  if (i18n.hasKey(SENTINEL_KEY, 'he') && i18n.hasKey(SENTINEL_KEY, 'en')) {
    return;
  }

  i18n.registerScope(AUTH_I18N_SCOPE, {
    he: heAuthCatalog as TranslationCatalog,
    en: enAuthCatalog as TranslationCatalog,
  });
}

export function provideAuthI18n(): EnvironmentProviders {
  return provideEnvironmentInitializer(() => {
    registerAuthI18nScope(inject(I18nService));
  });
}
