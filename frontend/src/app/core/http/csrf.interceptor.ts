import { DOCUMENT } from '@angular/common';
import type { HttpInterceptorFn } from '@angular/common/http';
import { inject } from '@angular/core';
import { isSameOriginApiRequest } from './api-url.util';

const UNSAFE_HTTP_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

export const csrfInterceptor: HttpInterceptorFn = (req, next) => {
  if (!UNSAFE_HTTP_METHODS.has(req.method.toUpperCase())) {
    return next(req);
  }

  const document = inject(DOCUMENT);
  if (!isSameOriginApiRequest(req.url, document)) {
    return next(req);
  }

  const withCsrf = req.clone({
    headers: req.headers.set('X-Requested-With', 'XMLHttpRequest'),
  });
  return next(withCsrf);
};
