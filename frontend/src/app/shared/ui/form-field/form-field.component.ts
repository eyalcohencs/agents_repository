import { ChangeDetectionStrategy, Component, input } from '@angular/core';
import { OtTranslatePipe } from '../../../core/i18n';

@Component({
  selector: 'ot-form-field',
  standalone: true,
  imports: [OtTranslatePipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <div class="ot-form-field" [class.ot-form-field--invalid]="!!(error() || errorKey())">
      @if (label() || labelKey()) {
        <label class="ot-form-field__label" [attr.for]="fieldId()">
          @if (labelKey()) {
            {{ labelKey() | otTranslate }}
          } @else {
            {{ label() }}
          }
          @if (required()) {
            <span class="ot-form-field__required" aria-hidden="true">*</span>
            <span class="ot-sr-only">{{ 'shared.form.required' | otTranslate }}</span>
          }
        </label>
      }

      <div class="ot-form-field__control">
        <ng-content />
      </div>

      @if (hint() || hintKey()) {
        <p class="ot-form-field__hint" [attr.id]="fieldId() ? fieldId() + '-hint' : null">
          @if (hintKey()) {
            {{ hintKey() | otTranslate }}
          } @else {
            {{ hint() }}
          }
        </p>
      }

      @if (error() || errorKey()) {
        <p
          class="ot-form-field__error"
          role="alert"
          [attr.id]="fieldId() ? fieldId() + '-error' : null"
        >
          @if (errorKey()) {
            {{ errorKey() | otTranslate }}
          } @else {
            {{ error() }}
          }
        </p>
      }
    </div>
  `,
  styles: [
    `
      .ot-form-field {
        display: flex;
        flex-direction: column;
        gap: 0.25rem;
        margin-block-end: 0.75rem;
        text-align: start;
      }

      .ot-form-field__label {
        font-size: 0.875rem;
        font-weight: 600;
        color: var(--ot-color-text, #0f172a);
      }

      .ot-form-field__required {
        color: var(--ot-color-danger, #b91c1c);
        margin-inline-start: 0.125rem;
      }

      .ot-form-field__control {
        display: flex;
        flex-direction: column;
      }

      .ot-form-field__hint {
        margin: 0;
        font-size: 0.8125rem;
        color: var(--ot-color-text-muted, #475569);
      }

      .ot-form-field__error {
        margin: 0;
        font-size: 0.8125rem;
        font-weight: 500;
        color: var(--ot-color-danger, #b91c1c);
      }

      .ot-sr-only {
        position: absolute;
        inline-size: 1px;
        block-size: 1px;
        overflow: hidden;
        clip-path: inset(50%);
        white-space: nowrap;
      }
    `,
  ],
})
export class OtFormFieldComponent {
  readonly fieldId = input<string | undefined>(undefined);
  readonly label = input<string | undefined>(undefined);
  readonly labelKey = input<string | undefined>(undefined);
  readonly hint = input<string | undefined>(undefined);
  readonly hintKey = input<string | undefined>(undefined);
  readonly error = input<string | undefined>(undefined);
  readonly errorKey = input<string | undefined>(undefined);
  readonly required = input<boolean>(false);
}
