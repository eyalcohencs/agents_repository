import { inject, provideEnvironmentInitializer } from '@angular/core';
import type { Routes } from '@angular/router';
import { I18nService } from '../../core';
import { registerMapI18nScope } from './map-i18n';
import { TrackMapPageComponent } from './track-map-page.component';

export const MAP_ROUTES: Routes = [
  {
    path: '',
    component: TrackMapPageComponent,
    providers: [
      provideEnvironmentInitializer(() => {
        registerMapI18nScope(inject(I18nService));
      }),
    ],
  },
];
