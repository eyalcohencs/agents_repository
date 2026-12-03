import { ChangeDetectionStrategy, Component, inject, input, output } from '@angular/core';
import type { DifficultyLevel } from '../../api-client';
import { I18nService, OtTranslatePipe } from '../../core';
import { difficultyColor, difficultyLevelToI18nKey } from '../../shared/contracts';
import { OtDialogComponent } from '../../shared/ui';
import type { NearbyEdgeMatch, RatableEdgeCandidate } from './edge-disambiguation';
import { registerMapI18nScope } from './map-i18n';

@Component({
  selector: 'ot-edge-disambiguation-dialog',
  standalone: true,
  imports: [OtDialogComponent, OtTranslatePipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <ot-dialog
      [open]="open()"
      titleKey="map.disambiguation.dialogTitle"
      descriptionKey="map.disambiguation.dialogDescription"
      [mobileFullScreen]="true"
      (closed)="closed.emit()"
    >
      <ul class="ot-edge-picker__list" data-testid="edge-disambiguation-list">
        @for (match of candidates(); track match.edge.edgeId) {
          <li class="ot-edge-picker__item">
            <button
              type="button"
              class="ot-edge-picker__option"
              [attr.data-edge-id]="match.edge.edgeId"
              (click)="edgeChosen.emit(match.edge)"
            >
              <span
                class="ot-edge-picker__swatch"
                [style.background-color]="colorForLevel(match.edge.displayLevel)"
                aria-hidden="true"
              ></span>
              <span class="ot-edge-picker__details">
                <span class="ot-edge-picker__title-row">
                  <strong>
                    {{ 'map.disambiguation.edgeLabel' | otTranslate: { edgeId: match.edge.edgeId } }}
                  </strong>
                  @if (match.edge.onActiveRoute) {
                    <span class="ot-edge-picker__route-tag">
                      {{ 'map.disambiguation.onRouteBadge' | otTranslate }}
                    </span>
                  }
                </span>
                <span class="ot-edge-picker__meta">
                  {{
                    'map.disambiguation.edgeMeta'
                      | otTranslate: {
                          avg: match.edge.avgDifficulty.toFixed(1),
                          level: levelLabel(match.edge.displayLevel),
                          count: match.edge.reportCount
                        }
                  }}
                </span>
              </span>
              <span class="ot-edge-picker__cta">
                {{ 'map.disambiguation.selectEdgeButton' | otTranslate }}
              </span>
            </button>
          </li>
        }
      </ul>

      <div otDialogActions>
        <button type="button" class="ot-edge-picker__cancel" (click)="closed.emit()">
          {{ 'shared.dialog.cancel' | otTranslate }}
        </button>
      </div>
    </ot-dialog>
  `,
  styles: [
    `
      .ot-edge-picker__list {
        list-style: none;
        margin: 0;
        padding: 0;
        display: flex;
        flex-direction: column;
        gap: 0.625rem;
      }

      .ot-edge-picker__option {
        inline-size: 100%;
        min-block-size: 3.25rem;
        display: flex;
        align-items: center;
        gap: 0.75rem;
        padding-block: 0.625rem;
        padding-inline: 0.875rem;
        border: 1px solid var(--ot-color-border, #cbd5e1);
        border-radius: var(--ot-radius-sm, 0.375rem);
        background-color: var(--ot-color-surface, #ffffff);
        color: var(--ot-color-text, #0f172a);
        text-align: start;
        cursor: pointer;
      }

      .ot-edge-picker__option:hover,
      .ot-edge-picker__option:focus-visible {
        border-color: var(--ot-color-primary, #1b5e20);
        background-color: var(--ot-color-surface-subtle, #f8fafc);
        outline: none;
      }

      .ot-edge-picker__swatch {
        inline-size: 0.875rem;
        block-size: 2.25rem;
        border-radius: 999px;
        flex-shrink: 0;
      }

      .ot-edge-picker__details {
        display: flex;
        flex-direction: column;
        gap: 0.2rem;
        flex: 1 1 auto;
        min-inline-size: 0;
      }

      .ot-edge-picker__title-row {
        display: flex;
        align-items: center;
        flex-wrap: wrap;
        gap: 0.375rem;
        font-size: 0.9375rem;
      }

      .ot-edge-picker__route-tag {
        padding-block: 0.125rem;
        padding-inline: 0.45rem;
        border-radius: 999px;
        background-color: #dbeafe;
        color: #1e40af;
        font-size: 0.75rem;
        font-weight: 600;
      }

      .ot-edge-picker__meta {
        font-size: 0.8125rem;
        color: var(--ot-color-text-muted, #475569);
      }

      .ot-edge-picker__cta {
        font-size: 0.8125rem;
        font-weight: 600;
        color: var(--ot-color-primary, #1b5e20);
        flex-shrink: 0;
      }

      .ot-edge-picker__cancel {
        min-block-size: 2.75rem;
        padding-block: 0.5rem;
        padding-inline: 1rem;
        border-radius: var(--ot-radius-sm, 0.375rem);
        border: 1px solid var(--ot-color-border, #cbd5e1);
        background-color: var(--ot-color-surface, #ffffff);
        color: var(--ot-color-text, #0f172a);
        font-weight: 600;
        cursor: pointer;
      }
    `,
  ],
})
export class EdgeDisambiguationDialogComponent {
  private readonly i18n = inject(I18nService);

  readonly open = input<boolean>(false);
  readonly candidates = input<readonly NearbyEdgeMatch[]>([]);

  readonly edgeChosen = output<RatableEdgeCandidate>();
  readonly closed = output<void>();

  constructor() {
    registerMapI18nScope(this.i18n);
  }

  colorForLevel(level: DifficultyLevel): string {
    return difficultyColor(level);
  }

  levelLabel(level: DifficultyLevel): string {
    this.i18n.language();
    return this.i18n.translate(difficultyLevelToI18nKey(level));
  }
}
