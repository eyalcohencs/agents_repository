import type { Routes } from '@angular/router';
import { OtAppShellComponent, adminGuard, authGuard } from './core';

export const routes: Routes = [
  {
    path: '',
    component: OtAppShellComponent,
    data: { useRouterOutlet: true },
    children: [
      {
        path: '',
        pathMatch: 'full',
        redirectTo: 'login',
      },
      {
        path: '',
        loadChildren: () => import('./features/auth/auth.routes').then((m) => m.AUTH_ROUTES),
      },
      {
        path: 'track-map',
        canActivate: [authGuard],
        loadChildren: () => import('./features/map/map.routes').then((m) => m.MAP_ROUTES),
      },
      {
        path: 'my-tracks',
        canActivate: [authGuard],
        loadChildren: () =>
          import('./features/my-tracks/my-tracks.routes').then((m) => m.MY_TRACKS_ROUTES),
      },
      {
        path: 'admin',
        canActivate: [adminGuard],
        loadChildren: () => import('./features/admin/admin.routes').then((m) => m.ADMIN_ROUTES),
      },
      {
        path: 'privacy-and-terms-of-use',
        loadChildren: () => import('./features/legal/legal.routes').then((m) => m.LEGAL_ROUTES),
      },
      {
        path: '404',
        loadChildren: () =>
          import('./features/not-found/not-found.routes').then((m) => m.NOT_FOUND_ROUTES),
      },
      {
        path: '**',
        loadChildren: () =>
          import('./features/not-found/not-found.routes').then((m) => m.NOT_FOUND_ROUTES),
      },
    ],
  },
];
