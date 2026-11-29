import { ChangeDetectionStrategy, Component, computed, inject, input } from '@angular/core';
import { HealthMonitorService, sanitizeSupportEmail } from '../../../core/health';
import { OtTranslatePipe } from '../../../core/i18n';

@Component({
  selector: 'ot-health-banner',
  standalone: true,
  imports: [OtTranslatePipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    @if (!effectiveHealthy()) {
      <div class="ot-health-banner" role="alert" aria-live="assertive">
        <span class="ot-health-banner__message">
          {{ 'shared.health.serverDown' | otTranslate }}
        </span>
        <a class="ot-health-banner__support" [href]="effectiveMailto()">
          {{ 'shared.health.contactSupport' | otTranslate }}
        </a>
      </div>
    }
  `,
  styles: [
    `
      .ot-health-banner {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: center;
        gap: 0.5rem 1rem;
        inline-size: 100%;
        padding-block: 0.625rem;
        padding-inline: 1rem;
        background-color: var(--ot-color-danger-bg, #dc2626);
        color: #ffffff;
        font-size: 0.9375rem;
        font-weight: 500;
        text-align: center;
      }

      .ot-health-banner__support {
        color: #ffffff;
        font-weight: 600;
        text-decoration: underline;
      }
    `,
  ],
})
export class OtHealthBannerComponent {
  private readonly healthMonitor = inject(HealthMonitorService);

  readonly healthyOverride = input<boolean | undefined>(undefined);
  readonly supportEmailOverride = input<string | undefined>(undefined);

  readonly effectiveHealthy = computed<boolean>(
    () => this.healthyOverride() ?? this.healthMonitor.isHealthy(),
  );

  readonly effectiveMailto = computed<string>(() => {
    const override = this.supportEmailOverride();
    if (override !== undefined) {
      return `mailto:${sanitizeSupportEmail(override)}`;
    }
    return this.healthMonitor.supportMailtoHref();
  });
}
