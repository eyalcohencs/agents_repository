import { provideHttpClient, withInterceptors } from '@angular/common/http';
import {
  type EnvironmentProviders,
  inject,
  makeEnvironmentProviders,
  provideEnvironmentInitializer,
} from '@angular/core';
import {
  authErrorInterceptor,
  csrfInterceptor,
  errorMappingInterceptor,
} from './http';
import { I18nService, OtDirectionality } from './i18n';

/**
 * Registers OnTrack core HTTP interceptors, runtime i18n, and RTL/LTR
 * directionality providers for `app.config.ts` wiring in T-025.
 */
export function provideOnTrackCore(): EnvironmentProviders {
  return makeEnvironmentProviders([
    provideHttpClient(
      withInterceptors([csrfInterceptor, authErrorInterceptor, errorMappingInterceptor]),
    ),
    provideEnvironmentInitializer(() => {
      inject(I18nService);
      inject(OtDirectionality);
    }),
  ]);
}
