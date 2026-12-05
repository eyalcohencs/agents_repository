import { ApplicationConfig, provideZoneChangeDetection } from '@angular/core';
import { provideRouter, withComponentInputBinding } from '@angular/router';
import { routes } from './app.routes';
import { provideOnTrackCore } from './core';
import { OT_LEAFLET_FACTORY, createLeafletMapAdapter } from './shared/map';

export const appConfig: ApplicationConfig = {
  providers: [
    provideZoneChangeDetection({ eventCoalescing: true }),
    provideRouter(routes, withComponentInputBinding()),
    provideOnTrackCore(),
    { provide: OT_LEAFLET_FACTORY, useValue: createLeafletMapAdapter },
  ],
};
