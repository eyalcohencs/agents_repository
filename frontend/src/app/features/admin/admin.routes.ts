import { inject, provideEnvironmentInitializer } from '@angular/core';
import type { Routes } from '@angular/router';
import { I18nService } from '../../core';
import { AdminConfigPageComponent } from './admin-config-page.component';
import { registerAdminI18nScope } from './admin-i18n';
import { AdminImportsPageComponent } from './admin-imports-page.component';
import { AdminPlaygroundPageComponent } from './admin-playground-page.component';
import { AdminRepositoryMapPageComponent } from './admin-repository-map-page.component';
import { AdminShellComponent } from './admin-shell.component';
import { AdminUsersPageComponent } from './admin-users-page.component';

export const ADMIN_ROUTES: Routes = [
  {
    path: '',
    component: AdminShellComponent,
    providers: [
      provideEnvironmentInitializer(() => {
        registerAdminI18nScope(inject(I18nService));
      }),
    ],
    children: [
      { path: '', pathMatch: 'full', redirectTo: 'config' },
      { path: 'config', component: AdminConfigPageComponent },
      { path: 'map', component: AdminRepositoryMapPageComponent },
      { path: 'users', component: AdminUsersPageComponent },
      { path: 'imports', component: AdminImportsPageComponent },
      { path: 'playground', component: AdminPlaygroundPageComponent },
    ],
  },
];
