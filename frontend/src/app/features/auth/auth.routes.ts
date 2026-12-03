import type { Routes } from '@angular/router';
import { guestGuard } from '../../core/auth';
import { provideAuthI18n } from './auth-i18n';
import { LoginPageComponent } from './login-page.component';
import { RegisterPageComponent } from './register-page.component';

export const AUTH_ROUTES: Routes = [
  {
    path: 'login',
    component: LoginPageComponent,
    canActivate: [guestGuard],
    providers: [provideAuthI18n()],
  },
  {
    path: 'register',
    component: RegisterPageComponent,
    canActivate: [guestGuard],
    providers: [provideAuthI18n()],
  },
];
