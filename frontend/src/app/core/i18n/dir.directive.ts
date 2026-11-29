import { Directive, computed, effect, inject, input, output } from '@angular/core';
import type { TextDirection } from '../../shared/contracts';
import { I18nService } from './i18n.service';
import { OtDirectionality } from './directionality.service';

@Directive({
  selector: '[otDir]',
  standalone: true,
  host: {
    '[attr.dir]': 'resolvedDir()',
    '[attr.lang]': 'activeLang()',
  },
})
export class OtDirDirective {
  private readonly directionality = inject(OtDirectionality);
  private readonly i18n = inject(I18nService);

  readonly otDir = input<TextDirection | 'auto' | ''>('');
  readonly otDirChange = output<TextDirection>();

  readonly resolvedDir = computed<TextDirection>(() => {
    const override = this.otDir();
    if (override === 'rtl' || override === 'ltr') {
      return override;
    }
    return this.directionality.valueSignal();
  });

  readonly activeLang = this.i18n.language;

  private lastEmitted: TextDirection | null = null;

  constructor() {
    effect(() => {
      const current = this.resolvedDir();
      if (this.lastEmitted !== null && this.lastEmitted !== current) {
        this.otDirChange.emit(current);
      }
      this.lastEmitted = current;
    });
  }
}
