import { ChangeDetectorRef, Pipe, PipeTransform, effect, inject } from '@angular/core';
import { I18nService, type TranslationParams } from './i18n.service';

@Pipe({
  name: 'otTranslate',
  standalone: true,
  pure: false,
})
export class OtTranslatePipe implements PipeTransform {
  private readonly i18n = inject(I18nService);
  private readonly cdr = inject(ChangeDetectorRef);

  constructor() {
    effect(() => {
      this.i18n.language();
      this.i18n.catalogVersion();
      this.cdr.markForCheck();
    });
  }

  transform(key: string | null | undefined, params?: TranslationParams): string {
    if (!key) {
      return '';
    }
    // Reading signals registers reactive dependencies when evaluated in templates.
    this.i18n.language();
    this.i18n.catalogVersion();
    return this.i18n.translate(key, params);
  }
}
