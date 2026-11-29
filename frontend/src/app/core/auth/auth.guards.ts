import { inject } from '@angular/core';
import { type CanActivateFn, Router } from '@angular/router';
import { map } from 'rxjs';
import { AuthStateService } from './auth-state.service';

export const authGuard: CanActivateFn = () => {
  const auth = inject(AuthStateService);
  const router = inject(Router);

  if (auth.isAuthenticated()) {
    return true;
  }

  if (!auth.initialized()) {
    return auth
      .restoreSession()
      .pipe(map(() => (auth.isAuthenticated() ? true : router.createUrlTree(['/login']))));
  }

  return router.createUrlTree(['/login']);
};

export const guestGuard: CanActivateFn = () => {
  const auth = inject(AuthStateService);
  const router = inject(Router);

  if (auth.isAuthenticated()) {
    return router.createUrlTree(['/track-map']);
  }

  if (!auth.initialized()) {
    return auth
      .restoreSession()
      .pipe(map(() => (auth.isAuthenticated() ? router.createUrlTree(['/track-map']) : true)));
  }

  return true;
};

export const adminGuard: CanActivateFn = () => {
  const auth = inject(AuthStateService);
  const router = inject(Router);

  if (auth.isAuthenticated()) {
    return auth.isAdmin() ? true : router.createUrlTree(['/track-map']);
  }

  if (!auth.initialized()) {
    return auth.restoreSession().pipe(
      map(() => {
        if (!auth.isAuthenticated()) {
          return router.createUrlTree(['/login']);
        }
        return auth.isAdmin() ? true : router.createUrlTree(['/track-map']);
      }),
    );
  }

  return router.createUrlTree(['/login']);
};
