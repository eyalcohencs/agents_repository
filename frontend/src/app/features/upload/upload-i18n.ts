import { type EnvironmentProviders, inject, provideEnvironmentInitializer } from '@angular/core';
import enUploadCatalog from '../../../assets/i18n/upload/en.json';
import heUploadCatalog from '../../../assets/i18n/upload/he.json';
import { I18nService, type TranslationCatalog } from '../../core/i18n';

export const UPLOAD_I18N_SCOPE = 'upload' as const;

const registeredInstances = new WeakSet<I18nService>();

/**
 * Idempotently registers the `upload` i18n scope (`he` + `en`) on the given `I18nService`.
 * Safe to invoke from both route environment initializers and standalone component constructors.
 */
export function registerUploadI18nScope(i18n: I18nService): void {
  if (registeredInstances.has(i18n)) {
    return;
  }

  i18n.registerScope(UPLOAD_I18N_SCOPE, {
    he: heUploadCatalog as TranslationCatalog,
    en: enUploadCatalog as TranslationCatalog,
  });
  registeredInstances.add(i18n);
}

export function provideUploadI18n(): EnvironmentProviders {
  return provideEnvironmentInitializer(() => {
    registerUploadI18nScope(inject(I18nService));
  });
}
