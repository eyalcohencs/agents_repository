import { ChangeDetectionStrategy, Component, input } from '@angular/core';
import type { DifficultyLevel } from '../../../api-client';
import { OtTranslatePipe } from '../../../core/i18n';
import {
  EXTERNAL_CONNECTOR_STYLE,
  difficultyColor,
  difficultyLevelToI18nKey,
} from '../../contracts';

interface LegendItem {
  readonly level: DifficultyLevel;
  readonly color: string;
  readonly labelKey: string;
}

const DIFFICULTY_ITEMS: readonly LegendItem[] = [
  {
    level: 1,
    color: difficultyColor(1),
    labelKey: difficultyLevelToI18nKey(1),
  },
  {
    level: 2,
    color: difficultyColor(2),
    labelKey: difficultyLevelToI18nKey(2),
  },
  {
    level: 3,
    color: difficultyColor(3),
    labelKey: difficultyLevelToI18nKey(3),
  },
];

@Component({
  selector: 'ot-difficulty-legend',
  standalone: true,
  imports: [OtTranslatePipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <section
      class="ot-difficulty-legend"
      [class.ot-difficulty-legend--compact]="compact()"
      [attr.aria-label]="'shared.difficulty.legendTitle' | otTranslate"
    >
      @if (!compact()) {
        <h2 class="ot-difficulty-legend__title">
          {{ 'shared.difficulty.legendTitle' | otTranslate }}
        </h2>
      }
      <ul class="ot-difficulty-legend__list">
        @for (item of items; track item.level) {
          <li class="ot-difficulty-legend__item" [attr.data-level]="item.level">
            <span
              class="ot-difficulty-legend__swatch"
              [style.background-color]="item.color"
              aria-hidden="true"
            ></span>
            <span class="ot-difficulty-legend__label">{{ item.labelKey | otTranslate }}</span>
          </li>
        }
        @if (showExternalConnectorNote()) {
          <li class="ot-difficulty-legend__item ot-difficulty-legend__item--external">
            <span
              class="ot-difficulty-legend__swatch ot-difficulty-legend__swatch--dashed"
              [style.border-color]="externalColor"
              aria-hidden="true"
            ></span>
            <span class="ot-difficulty-legend__label">
              {{ 'shared.difficulty.externalConnectorNote' | otTranslate }}
            </span>
          </li>
        }
      </ul>
    </section>
  `,
  styles: [
    `
      .ot-difficulty-legend {
        background-color: var(--ot-color-surface, #ffffff);
        border: 1px solid var(--ot-color-border, #cbd5e1);
        border-radius: var(--ot-radius-md, 0.5rem);
        padding-block: 0.625rem;
        padding-inline: 0.875rem;
        text-align: start;
      }

      .ot-difficulty-legend__title {
        margin-block: 0 0.5rem;
        font-size: 0.875rem;
        font-weight: 600;
        color: var(--ot-color-text, #0f172a);
      }

      .ot-difficulty-legend__list {
        list-style: none;
        margin: 0;
        padding: 0;
        display: flex;
        flex-wrap: wrap;
        gap: 0.5rem 1rem;
      }

      .ot-difficulty-legend--compact {
        padding-block: 0.375rem;
        padding-inline: 0.625rem;
      }

      .ot-difficulty-legend__item {
        display: inline-flex;
        align-items: center;
        gap: 0.375rem;
        font-size: 0.8125rem;
        color: var(--ot-color-text, #0f172a);
      }

      .ot-difficulty-legend__swatch {
        display: inline-block;
        inline-size: 1.25rem;
        block-size: 0.375rem;
        border-radius: 999px;
        flex-shrink: 0;
      }

      .ot-difficulty-legend__swatch--dashed {
        background: transparent;
        block-size: 0;
        border-block-start-width: 3px;
        border-block-start-style: dashed;
        border-radius: 0;
      }
    `,
  ],
})
export class OtDifficultyLegendComponent {
  readonly showExternalConnectorNote = input<boolean>(true);
  readonly compact = input<boolean>(false);

  readonly items = DIFFICULTY_ITEMS;
  readonly externalColor = EXTERNAL_CONNECTOR_STYLE.color;
}
