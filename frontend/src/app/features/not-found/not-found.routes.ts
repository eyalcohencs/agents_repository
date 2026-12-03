import type { Routes } from '@angular/router';
import { provideAuthI18n } from '../auth/auth-i18n';
import { NotFoundPageComponent } from './not-found-page.component';

export const NOT_FOUND_ROUTES: Routes = [
  {
    path: '',
    component: NotFoundPageComponent,
    providers: [provideAuthI18n()],
  },
];
