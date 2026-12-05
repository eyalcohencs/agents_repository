import type { Routes } from '@angular/router';
import { provideUploadI18n } from '../upload';
import { MyTracksPageComponent } from './my-tracks-page.component';

export const MY_TRACKS_ROUTES: Routes = [
  {
    path: '',
    component: MyTracksPageComponent,
    providers: [provideUploadI18n()],
  },
];
