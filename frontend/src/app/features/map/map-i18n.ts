import enMapCatalog from '../../../assets/i18n/map/en.json';
import heMapCatalog from '../../../assets/i18n/map/he.json';
import type { I18nService, TranslationCatalog } from '../../core/i18n';

const registeredInstances = new WeakSet<I18nService>();

/**
 * Idempotently registers the `map` i18n scope on the given `I18nService` instance.
 * Safe to call both in route `providers` and component constructors.
 */
export function registerMapI18nScope(i18n: I18nService): void {
  if (registeredInstances.has(i18n)) {
    return;
  }
  i18n.registerScope('map', {
    he: heMapCatalog as TranslationCatalog,
    en: enMapCatalog as TranslationCatalog,
  });
  registeredInstances.add(i18n);
}
