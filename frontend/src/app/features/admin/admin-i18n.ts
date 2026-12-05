import enAdminCatalog from '../../../assets/i18n/admin/en.json';
import heAdminCatalog from '../../../assets/i18n/admin/he.json';
import type { I18nService, NormalizedApiError, TranslationCatalog } from '../../core';

const registeredInstances = new WeakSet<I18nService>();
const FALLBACK_ERROR_I18N_KEY = 'shared.errors.INTERNAL_ERROR';

/**
 * Idempotently registers the `admin` i18n scope on the given `I18nService` instance.
 * Safe to call both in route `providers` and component constructors.
 */
export function registerAdminI18nScope(i18n: I18nService): void {
  if (registeredInstances.has(i18n)) {
    return;
  }
  i18n.registerScope('admin', {
    he: heAdminCatalog as TranslationCatalog,
    en: enAdminCatalog as TranslationCatalog,
  });
  registeredInstances.add(i18n);
}

/**
 * Safely resolves an API error's i18n key against the loaded catalogs, falling back
 * to `shared.errors.INTERNAL_ERROR` so unrecognized server/proxy codes never leak raw keys.
 */
export function resolveAdminErrorKey(i18n: I18nService, err: NormalizedApiError): string {
  return i18n.hasKey(err.i18nKey) ? err.i18nKey : FALLBACK_ERROR_I18N_KEY;
}
