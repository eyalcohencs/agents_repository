import { ChangeDetectionStrategy, Component, computed, inject, input } from '@angular/core';
import type {
  ContributionLevelInfo,
  ContributionLevelKey,
  ContributionLevelLabel,
} from '../../../api-client';
import { I18nService, OtTranslatePipe } from '../../../core/i18n';
import { contributionLevelToI18nKey } from '../../contracts';

const LABEL_TO_BADGE_KEY: Readonly<Record<ContributionLevelLabel, ContributionLevelKey>> = {
  Explorer: 'explorer',
  Adventurer: 'adventurer',
  Trailblazer: 'trailblazer',
  'Trail Master': 'trail_master',
};

@Component({
  selector: 'ot-contribution-badge',
  standalone: true,
  imports: [OtTranslatePipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <span
      class="ot-contribution-badge"
      [class]="'ot-contribution-badge ot-contribution-badge--' + contributionLevel().badge_key"
      [class.ot-contribution-badge--compact]="compact()"
      [attr.data-badge-key]="contributionLevel().badge_key"
    >
      <span class="ot-contribution-badge__icon" aria-hidden="true">
        @switch (contributionLevel().badge_key) {
          @case ('explorer') {
            <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2">
              <circle cx="12" cy="12" r="9" />
              <polygon points="10,10 16,8 14,14 8,16" fill="currentColor" />
            </svg>
          }
          @case ('adventurer') {
            <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2">
              <path d="M3 19L10 6l4 7 3-4 4 10H3z" />
            </svg>
          }
          @case ('trailblazer') {
            <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2">
              <path d="M12 2l3 7h7l-5.5 4.5 2 7.5L12 16.5 5.5 21l2-7.5L2 9h7l3-7z" />
            </svg>
          }
          @case ('trail_master') {
            <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2">
              <path d="M4 17l2-9 6 4 6-4 2 9H4z" />
              <line x1="4" y1="20" x2="20" y2="20" />
            </svg>
          }
        }
      </span>

      <span class="ot-contribution-badge__label">
        {{ levelLabelKey() | otTranslate }}
      </span>

      <span class="ot-contribution-badge__count">
        {{
          'shared.contributionLevels.activeTracksCount'
            | otTranslate: { count: contributionLevel().active_count }
        }}
      </span>

      @if (showProgress() && hasNextTarget()) {
        <span class="ot-contribution-badge__progress">
          {{
            'shared.contributionLevels.tracksToNext'
              | otTranslate: {
                  remaining: contributionLevel().tracks_to_next,
                  nextLevel: nextLevelTranslated(),
                }
          }}
        </span>
      }
    </span>
  `,
  styles: [
    `
      .ot-contribution-badge {
        display: inline-flex;
        align-items: center;
        flex-wrap: wrap;
        gap: 0.375rem;
        padding-block: 0.25rem;
        padding-inline: 0.625rem;
        border-radius: 999px;
        font-size: 0.8125rem;
        font-weight: 600;
        border: 1px solid transparent;
      }

      .ot-contribution-badge--explorer {
        background-color: #ecfdf5;
        border-color: #a7f3d0;
        color: #065f46;
      }

      .ot-contribution-badge--adventurer {
        background-color: #eff6ff;
        border-color: #bfdbfe;
        color: #1e40af;
      }

      .ot-contribution-badge--trailblazer {
        background-color: #fff7ed;
        border-color: #fed7aa;
        color: #9a3412;
      }

      .ot-contribution-badge--trail_master {
        background-color: #fefce8;
        border-color: #fde047;
        color: #854d0e;
      }

      .ot-contribution-badge__icon {
        display: inline-flex;
        align-items: center;
      }

      .ot-contribution-badge__count,
      .ot-contribution-badge__progress {
        font-weight: 400;
        opacity: 0.9;
      }
    `,
  ],
})
export class OtContributionBadgeComponent {
  private readonly i18n = inject(I18nService);

  readonly contributionLevel = input.required<ContributionLevelInfo>();
  readonly showProgress = input<boolean>(true);
  readonly compact = input<boolean>(false);

  readonly levelLabelKey = computed(() =>
    contributionLevelToI18nKey(this.contributionLevel().badge_key),
  );

  readonly hasNextTarget = computed<boolean>(() => {
    const info = this.contributionLevel();
    if (info.badge_key === 'trail_master') {
      return false;
    }
    return (
      info.next_level !== null &&
      info.next_level !== undefined &&
      info.tracks_to_next !== null &&
      info.tracks_to_next !== undefined &&
      info.tracks_to_next > 0
    );
  });

  readonly nextLevelTranslated = computed<string>(() => {
    this.i18n.language();
    const nextLabel = this.contributionLevel().next_level;
    if (!nextLabel) {
      return '';
    }
    const nextKey = LABEL_TO_BADGE_KEY[nextLabel];
    return this.i18n.translate(contributionLevelToI18nKey(nextKey));
  });
}
