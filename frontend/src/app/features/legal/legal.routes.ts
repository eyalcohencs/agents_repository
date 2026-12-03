import type { Routes } from '@angular/router';
import { provideAuthI18n } from '../auth/auth-i18n';
import { LegalPageComponent } from './legal-page.component';

export const LEGAL_ROUTES: Routes = [
  {
    path: '',
    component: LegalPageComponent,
    providers: [provideAuthI18n()],
  },
];
