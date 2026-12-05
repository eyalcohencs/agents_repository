import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  OnInit,
  inject,
  signal,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { finalize } from 'rxjs';
import { OnTrackApiClient, type AdminUserSchema, type UserRole } from '../../api-client';
import {
  ApiErrorService,
  I18nService,
  OtDirDirective,
  OtTranslatePipe,
  type NormalizedApiError,
  type TranslationParams,
} from '../../core';
import { registerAdminI18nScope, resolveAdminErrorKey } from './admin-i18n';

@Component({
  selector: 'ot-admin-users-page',
  standalone: true,
  imports: [OtDirDirective, OtTranslatePipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <section class="ot-admin-users" otDir data-testid="admin-users-page">
      <header class="ot-admin-users__header">
        <div>
          <h2 class="ot-admin-users__title">{{ 'admin.users.title' | otTranslate }}</h2>
          <p class="ot-admin-users__desc">{{ 'admin.users.description' | otTranslate }}</p>
        </div>

        <button
          type="button"
          class="ot-btn"
          [disabled]="loading()"
          data-testid="users-refresh-btn"
          (click)="loadUsers()"
        >
          {{ 'admin.users.actions.refresh' | otTranslate }}
        </button>
      </header>

      @if (error(); as err) {
        <div class="ot-alert ot-alert--error" role="alert" data-testid="users-load-error">
          {{ errorKey(err) | otTranslate: errorParams(err) }}
        </div>
      }

      @if (loading()) {
        <p class="ot-admin-users__status" role="status" data-testid="users-loading">
          {{ 'admin.users.loading' | otTranslate }}
        </p>
      } @else if (users().length === 0 && !error()) {
        <p class="ot-admin-users__status" role="status" data-testid="users-empty">
          {{ 'admin.users.empty' | otTranslate }}
        </p>
      } @else if (users().length > 0) {
        <p class="ot-admin-users__count" data-testid="users-count">
          {{ 'admin.users.count' | otTranslate: { count: users().length } }}
        </p>

        <div class="ot-table-wrapper">
          <table
            class="ot-users-table"
            [attr.aria-label]="'admin.users.tableLabel' | otTranslate"
            data-testid="users-table"
          >
            <thead>
              <tr>
                <th scope="col">{{ 'admin.users.columns.id' | otTranslate }}</th>
                <th scope="col">{{ 'admin.users.columns.username' | otTranslate }}</th>
                <th scope="col">{{ 'admin.users.columns.firstName' | otTranslate }}</th>
                <th scope="col">{{ 'admin.users.columns.lastName' | otTranslate }}</th>
                <th scope="col">{{ 'admin.users.columns.email' | otTranslate }}</th>
                <th scope="col">{{ 'admin.users.columns.userType' | otTranslate }}</th>
              </tr>
            </thead>
            <tbody>
              @for (user of users(); track user.id) {
                <tr [attr.data-testid]="'user-row-' + user.id">
                  <td><bdi>{{ user.id }}</bdi></td>
                  <td><bdi>{{ user.username }}</bdi></td>
                  <td><bdi>{{ user.first_name }}</bdi></td>
                  <td><bdi>{{ user.last_name }}</bdi></td>
                  <td><bdi>{{ user.email }}</bdi></td>
                  <td>
                    <span
                      class="ot-role-badge"
                      [class.ot-role-badge--system]="user.user_type === 'system'"
                      [class.ot-role-badge--inactive]="user.user_type === 'inactive'"
                    >
                      {{ roleKey(user.user_type) | otTranslate }}
                    </span>
                  </td>
                </tr>
              }
            </tbody>
          </table>
        </div>
      }
    </section>
  `,
  styles: [
    `
      .ot-admin-users {
        display: flex;
        flex-direction: column;
        gap: var(--ot-space-3, 0.75rem);
        text-align: start;
      }

      .ot-admin-users__header {
        display: flex;
        flex-wrap: wrap;
        align-items: flex-start;
        justify-content: space-between;
        gap: var(--ot-space-3, 0.75rem);
      }

      .ot-admin-users__title {
        margin: 0;
        font-size: 1.25rem;
        font-weight: 700;
        color: var(--ot-color-text, #0f172a);
      }

      .ot-admin-users__desc {
        margin-block-start: var(--ot-space-1, 0.25rem);
        margin-block-end: 0;
        font-size: 0.9375rem;
        color: var(--ot-color-text-muted, #475569);
      }

      .ot-admin-users__status,
      .ot-admin-users__count {
        margin: 0;
        font-size: 0.875rem;
        color: var(--ot-color-text-muted, #475569);
      }

      .ot-table-wrapper {
        inline-size: 100%;
        max-inline-size: 100%;
        overflow-x: auto;
        border: 1px solid var(--ot-color-border, #cbd5e1);
        border-radius: var(--ot-radius-md, 0.5rem);
        background-color: var(--ot-color-surface, #ffffff);
      }

      .ot-users-table {
        inline-size: 100%;
        border-collapse: collapse;
        font-size: 0.9375rem;
      }

      .ot-users-table th,
      .ot-users-table td {
        padding-block: var(--ot-space-3, 0.75rem);
        padding-inline: var(--ot-space-3, 0.75rem);
        text-align: start;
        border-block-end: 1px solid var(--ot-color-border, #cbd5e1);
        white-space: nowrap;
      }

      .ot-users-table th {
        background-color: var(--ot-color-surface-subtle, #f1f5f9);
        font-weight: 600;
        color: var(--ot-color-text, #0f172a);
      }

      .ot-users-table tbody tr:last-child td {
        border-block-end: 0;
      }

      .ot-role-badge {
        display: inline-flex;
        align-items: center;
        padding-block: 0.125rem;
        padding-inline: 0.5rem;
        border-radius: 9999px;
        font-size: 0.8125rem;
        font-weight: 600;
        background-color: var(--ot-color-surface-subtle, #f1f5f9);
        color: var(--ot-color-text, #0f172a);
      }

      .ot-role-badge.ot-role-badge--system {
        background-color: #dcfce7;
        color: #166534;
      }

      .ot-role-badge.ot-role-badge--inactive {
        background-color: #fee2e2;
        color: var(--ot-color-danger, #b91c1c);
      }

      .ot-alert--error {
        padding-block: var(--ot-space-3, 0.75rem);
        padding-inline: var(--ot-space-4, 1rem);
        border-radius: var(--ot-radius-sm, 0.375rem);
        background-color: #fef2f2;
        border: 1px solid #fca5a5;
        color: var(--ot-color-danger, #b91c1c);
      }
    `,
  ],
})
export class AdminUsersPageComponent implements OnInit {
  private readonly api = inject(OnTrackApiClient);
  private readonly apiError = inject(ApiErrorService);
  private readonly i18n = inject(I18nService);
  private readonly destroyRef = inject(DestroyRef);

  readonly loading = signal<boolean>(true);
  readonly users = signal<readonly AdminUserSchema[]>([]);
  readonly error = signal<NormalizedApiError | null>(null);

  constructor() {
    registerAdminI18nScope(this.i18n);
  }

  ngOnInit(): void {
    this.loadUsers();
  }

  loadUsers(): void {
    this.loading.set(true);
    this.error.set(null);

    // AC-49: Users Directory load MUST NOT trigger the global loading overlay.
    this.api
      .getAdminUsers()
      .pipe(
        takeUntilDestroyed(this.destroyRef),
        finalize(() => this.loading.set(false)),
      )
      .subscribe({
        next: (response) => {
          this.users.set(response.users);
        },
        error: (err: unknown) => {
          this.error.set(this.apiError.getNormalizedError(err));
        },
      });
  }

  roleKey(role: UserRole): string {
    switch (role) {
      case 'system':
        return 'admin.users.roles.system';
      case 'inactive':
        return 'admin.users.roles.inactive';
      default:
        return 'admin.users.roles.regular';
    }
  }

  errorKey(err: NormalizedApiError): string {
    return resolveAdminErrorKey(this.i18n, err);
  }

  errorParams(err: NormalizedApiError): TranslationParams | undefined {
    if (err.retryAfterSeconds !== null) {
      return { seconds: err.retryAfterSeconds };
    }
    return undefined;
  }
}
