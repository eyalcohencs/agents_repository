import type { HttpInterceptorFn } from '@angular/common/http';
import { inject } from '@angular/core';
import { catchError, throwError } from 'rxjs';
import { ApiErrorService } from './api-error.service';

export const errorMappingInterceptor: HttpInterceptorFn = (req, next) => {
  const apiErrors = inject(ApiErrorService);

  return next(req).pipe(
    catchError((error: unknown) => {
      apiErrors.recordAndAttach(error);
      return throwError(() => error);
    }),
  );
};
