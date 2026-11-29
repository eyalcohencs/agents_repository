import { DOCUMENT } from '@angular/common';
import { HttpErrorResponse, type HttpInterceptorFn } from '@angular/common/http';
import { inject } from '@angular/core';
import { catchError, throwError } from 'rxjs';
import { AuthStateService } from '../auth/auth-state.service';
import { extractSameOriginApiPath } from './api-url.util';

const EXCLUDED_AUTH_PATHS = new Set([
  '/api/auth/login',
  '/api/auth/register',
  '/api/auth/logout',
  '/api/auth/me',
]);

export const authErrorInterceptor: HttpInterceptorFn = (req, next) => {
  const authState = inject(AuthStateService);
  const document = inject(DOCUMENT);

  return next(req).pipe(
    catchError((error: unknown) => {
      if (error instanceof HttpErrorResponse && error.status === 401) {
        const pathname = extractSameOriginApiPath(req.url, document);
        if (pathname !== null && !EXCLUDED_AUTH_PATHS.has(pathname)) {
          authState.clearLocalSession({ navigateToLogin: true });
        }
      }
      return throwError(() => error);
    }),
  );
};
