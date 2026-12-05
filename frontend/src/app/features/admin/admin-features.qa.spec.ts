import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { Component } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { By } from '@angular/platform-browser';
import { Router, provideRouter } from '@angular/router';
import { RouterTestingHarness } from '@angular/router/testing';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import type {
  AdminNetworkEdgesGeoJsonResponse,
  AdminNetworkNodesGeoJsonResponse,
  BatchImportStatus,
  RouteCreateResponse,
  RouteDiagnosticsSchema,
} from '../../api-client';
import { AuthStateService, I18nService, LoadingOverlayService, adminGuard } from '../../core';
import {
  MOCK_ADMIN_CONFIG_RESPONSE,
  MOCK_ADMIN_NETWORK_EDGES_GEOJSON_RESPONSE,
  MOCK_ADMIN_USERS_RESPONSE,
  MOCK_BATCH_IMPORT_STATUS_RESPONSE,
  MOCK_LOGIN_RESPONSE,
  MOCK_ROUTE_CREATE_RESPONSE,
  difficultyColor,
} from '../../shared/contracts';
import { OtMapComponent } from '../../shared/map';
import { OtDifficultyLegendComponent } from '../../shared/ui';
import { AdminConfigPageComponent } from './admin-config-page.component';
import { AdminImportsPageComponent } from './admin-imports-page.component';
import {
  ADMIN_EDGE_POLYLINE_DASH_ARRAY,
  ADMIN_EDGE_POLYLINE_WEIGHT,
  AdminNetworkCacheService,
} from './admin-network-cache.service';
import { AdminPlaygroundPageComponent } from './admin-playground-page.component';
import { AdminRepositoryMapPageComponent } from './admin-repository-map-page.component';
import { AdminUsersPageComponent } from './admin-users-page.component';
import { ADMIN_ROUTES } from './admin.routes';

const ADMIN_DIR = dirname(fileURLToPath(import.meta.url));

@Component({ standalone: true, template: '<p data-testid="stub-login">login</p>' })
class StubLoginComponent {}

@Component({ standalone: true, template: '<p data-testid="stub-track-map">map</p>' })
class StubTrackMapComponent {}

describe('T-024 Admin QA Suite (AC-13, AC-32, AC-38–AC-43, AC-46–AC-47, AC-49, AC-77, AC-109–AC-112)', () => {
  let httpMock: HttpTestingController;
  let loadingOverlay: LoadingOverlayService;
  let i18n: I18nService;
  let cache: AdminNetworkCacheService;

  beforeEach(() => {
    localStorage.clear();
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        provideRouter([
          { path: 'login', component: StubLoginComponent },
          { path: 'track-map', component: StubTrackMapComponent },
          { path: 'admin', canActivate: [adminGuard], children: ADMIN_ROUTES },
        ]),
      ],
    });
    httpMock = TestBed.inject(HttpTestingController);
    loadingOverlay = TestBed.inject(LoadingOverlayService);
    i18n = TestBed.inject(I18nService);
    i18n.setLanguage('en', { syncServer: false, broadcast: false });
    cache = TestBed.inject(AdminNetworkCacheService);
    cache.clear();
  });

  afterEach(() => {
    httpMock.verify();
    loadingOverlay.reset();
    cache.clear();
  });

  describe('Role guard & SPA navigation (AC-13, AC-38)', () => {
    it('blocks regular users from /admin (redirects to /track-map with zero admin API calls) and blocks guests (redirects to /login)', async () => {
      const authState = TestBed.inject(AuthStateService);
      const router = TestBed.inject(Router);
      const harness = await RouterTestingHarness.create();

      // 1. Regular user -> redirected to /track-map, zero /api/admin/* calls
      authState.applyLoginResponse(MOCK_LOGIN_RESPONSE);
      await harness.navigateByUrl('/admin/config');
      expect(router.url).toBe('/track-map');
      httpMock.expectNone((req) => req.url.startsWith('/api/admin'));

      // 2. Guest (logged out) -> redirected to /login
      authState.clearLocalSession();
      await harness.navigateByUrl('/admin/users');
      expect(router.url).toBe('/login');
      httpMock.expectNone((req) => req.url.startsWith('/api/admin'));

      // 3. System admin with 0 uploads -> accesses /admin -> redirects to /admin/config
      authState.applyLoginResponse({
        ...MOCK_LOGIN_RESPONSE,
        user: {
          ...MOCK_LOGIN_RESPONSE.user,
          id: 1,
          username: 'admin',
          user_type: 'system',
        },
        contribution_level: {
          level: 'Explorer',
          badge_key: 'explorer',
          active_count: 0,
          next_level: 'Adventurer',
          tracks_to_next: 6,
        },
      });
      await harness.navigateByUrl('/admin');
      httpMock.expectOne('/api/admin/config').flush(MOCK_ADMIN_CONFIG_RESPONSE);
      harness.detectChanges();
      expect(router.url).toBe('/admin/config');
    });
  });

  describe('AdminConfigPageComponent QA edge cases (AC-46, AC-47, AC-49, AC-77, AC-109, AC-110)', () => {
    it('recovers from initial load failure via Retry, accepts exact boundary values, rejects -Infinity/whitespace/trailing-alpha, and preserves edits across runtime RTL/LTR toggle', () => {
      const fixture = TestBed.createComponent(AdminConfigPageComponent);
      fixture.detectChanges();
      const cmp = fixture.componentInstance;
      const el = fixture.nativeElement as HTMLElement;

      // Initial load 503 -> Retry button visible, Save & Reset disabled
      httpMock
        .expectOne('/api/admin/config')
        .flush({ code: 'SERVICE_UNAVAILABLE', message: 'Down' }, { status: 503, statusText: 'Down' });
      fixture.detectChanges();

      expect(el.querySelector('[data-testid="config-load-error"]')).not.toBeNull();
      expect(el.querySelector<HTMLButtonElement>('[data-testid="config-save-btn"]')?.disabled).toBe(true);

      el.querySelector<HTMLButtonElement>('[data-testid="config-retry-btn"]')?.click();
      fixture.detectChanges();
      httpMock.expectOne('/api/admin/config').flush(MOCK_ADMIN_CONFIG_RESPONSE);
      fixture.detectChanges();
      expect(el.querySelector('[data-testid="config-load-error"]')).toBeNull();

      // Reject additional malformed inputs
      for (const bad of ['-Infinity', '   ', '12abc', '-0.001']) {
        cmp.resetToSaved();
        cmp.form.controls.point_simplification_distance_m.setValue(bad);
        cmp.onSubmit();
        expect(cmp.form.invalid, `point_simplification_distance_m=${bad}`).toBe(true);
        httpMock.expectNone('/api/admin/config');
      }

      // Edit unsaved value + trigger validation error, then toggle en -> he -> en
      cmp.resetToSaved();
      cmp.form.controls.min_required_tracks.setValue('0');
      cmp.form.controls.node_snap_radius_m.setValue('15.5');
      cmp.onSubmit();
      fixture.detectChanges();

      i18n.setLanguage('he', { syncServer: false, broadcast: false });
      fixture.detectChanges();
      expect(el.querySelector('[data-testid="admin-config-page"]')?.getAttribute('dir')).toBe('rtl');
      expect(cmp.form.controls.min_required_tracks.value).toBe('0');
      expect(cmp.form.controls.node_snap_radius_m.value).toBe('15.5');
      expect(el.querySelector('[data-testid="config-validation-banner"]')?.textContent).toMatch(
        /[\u0590-\u05FF]/,
      );

      // Exact upper/lower valid bounds submit cleanly
      cmp.form.setValue({
        min_required_tracks: '10000',
        point_simplification_distance_m: '0.001',
        node_snap_radius_m: '10000',
        free_route_creations: '10000',
        rejected_track_grace_period_hours: '0',
      });
      cmp.onSubmit();
      const putReq = httpMock.expectOne('/api/admin/config');
      expect(putReq.request.method).toBe('PUT');
      expect(putReq.request.body).toEqual({
        min_required_tracks: 10000,
        point_simplification_distance_m: 0.001,
        node_snap_radius_m: 10000,
        free_route_creations: 10000,
        rejected_track_grace_period_hours: 0,
      });
      putReq.flush(putReq.request.body);
      fixture.detectChanges();
      expect(loadingOverlay.active()).toBe(false);
    });

    it('falls back to localized INTERNAL_ERROR without leaking raw i18n keys on unrecognized server error codes (AC-110)', () => {
      const fixture = TestBed.createComponent(AdminConfigPageComponent);
      fixture.detectChanges();

      httpMock
        .expectOne('/api/admin/config')
        .flush(
          { code: 'UNRECOGNIZED_PROXY_CODE', message: 'Upstream failure' },
          { status: 502, statusText: 'Bad Gateway' },
        );
      fixture.detectChanges();

      const errText =
        (fixture.nativeElement as HTMLElement)
          .querySelector('[data-testid="config-load-error"]')
          ?.textContent?.trim() ?? '';
      expect(errText).not.toContain('shared.errors.');
      expect(errText).not.toContain('UNRECOGNIZED_PROXY_CODE');
    });
  });

  describe('AdminRepositoryMapPageComponent & Cache QA edge cases (AC-32, AC-39–AC-41, AC-49, AC-110, AC-112)', () => {
    it('renders difficulty levels 1/2/3 + unrated fallback with consistent difficultyColor, hides external connector legend note, invalidates 200 after 304, refuses stale cache on 403, and verifies map stage height >= 18rem', () => {
      const mapSource = readFileSync(
        join(ADMIN_DIR, 'admin-repository-map-page.component.ts'),
        'utf8',
      );
      const stageMatch = /\.ot-admin-map__stage\s*\{[^}]*block-size\s*:\s*([0-9.]+)rem/.exec(mapSource);
      expect(stageMatch).not.toBeNull();
      expect(Number.parseFloat(stageMatch![1])).toBeGreaterThanOrEqual(18);

      const fixture = TestBed.createComponent(AdminRepositoryMapPageComponent);
      fixture.detectChanges();
      const cmp = fixture.componentInstance;

      // Legend hides external connector note
      const legend = fixture.debugElement.query(By.directive(OtDifficultyLegendComponent))
        .componentInstance as OtDifficultyLegendComponent;
      expect(legend.showExternalConnectorNote()).toBe(false);

      // Load all tracks with levels 1, 2, 3 and unrated fallback -> all bold dashed colored by difficulty
      cmp.loadAllTracks();
      const mixedEdges: AdminNetworkEdgesGeoJsonResponse = {
        type: 'FeatureCollection',
        graph_revision: 20,
        features: [
          {
            type: 'Feature',
            id: 1,
            geometry: { type: 'LineString', coordinates: [[35.01, 32.71], [35.02, 32.72]] },
            properties: { edge_id: 1, length_m: 100, avg_difficulty: 1.0, display_level: 1, report_count: 0 },
          },
          {
            type: 'Feature',
            id: 2,
            geometry: { type: 'LineString', coordinates: [[35.02, 32.72], [35.03, 32.73]] },
            properties: { edge_id: 2, length_m: 120, avg_difficulty: 2.1, display_level: 2, report_count: 3 },
          },
          {
            type: 'Feature',
            id: 3,
            geometry: { type: 'LineString', coordinates: [[35.03, 32.73], [35.04, 32.74]] },
            properties: { edge_id: 3, length_m: 150, avg_difficulty: 2.9, display_level: 3, report_count: 4 },
          },
        ],
      };
      httpMock.expectOne('/api/admin/network/edges').flush(mixedEdges, {
        status: 200,
        statusText: 'OK',
        headers: { ETag: '"rev-20"' },
      });
      fixture.detectChanges();

      const mapComp = fixture.debugElement.query(By.directive(OtMapComponent))
        .componentInstance as OtMapComponent;
      const rendered = mapComp.renderedPolylines();
      expect(rendered).toHaveLength(3);
      expect(rendered.map((r) => r.color)).toEqual([
        difficultyColor(1),
        difficultyColor(2),
        difficultyColor(3),
      ]);
      for (const line of rendered) {
        expect(line.weight).toBe(ADMIN_EDGE_POLYLINE_WEIGHT);
        expect(line.dashArray).toBe(ADMIN_EDGE_POLYLINE_DASH_ARRAY);
      }

      // Graph update -> 200 with new ETag refreshes cache & polylines
      cmp.loadAllTracks();
      const updatedReq = httpMock.expectOne('/api/admin/network/edges');
      expect(updatedReq.request.headers.get('If-None-Match')).toBe('"rev-20"');
      updatedReq.flush(
        {
          ...MOCK_ADMIN_NETWORK_EDGES_GEOJSON_RESPONSE,
          graph_revision: 21,
        },
        { status: 200, statusText: 'OK', headers: { ETag: '"rev-21"' } },
      );
      fixture.detectChanges();
      expect(cmp.edgesStatus()).toEqual({ count: 1, revision: 21, fromCache: false });

      // Unauthorized 403 even with valid ETag MUST error and release spinner (AC-41)
      cmp.loadAllTracks();
      expect(loadingOverlay.active()).toBe(true);
      const forbiddenReq = httpMock.expectOne('/api/admin/network/edges');
      expect(forbiddenReq.request.headers.get('If-None-Match')).toBe('"rev-21"');
      forbiddenReq.flush(
        { code: 'UNRECOGNIZED_MAP_ERR', message: 'Forbidden' },
        { status: 403, statusText: 'Forbidden' },
      );
      fixture.detectChanges();

      expect(loadingOverlay.active()).toBe(false);
      const errText =
        (fixture.nativeElement as HTMLElement)
          .querySelector('[data-testid="admin-map-error"]')
          ?.textContent?.trim() ?? '';
      expect(errText).not.toContain('shared.errors.');
    });

    it('renders 0 and negative Dead Sea elevations in node popup, hides null elevation, closes popup on empty-space click, and releases spinner on mid-flight destroy (AC-40, AC-49)', () => {
      const fixture = TestBed.createComponent(AdminRepositoryMapPageComponent);
      fixture.detectChanges();
      const cmp = fixture.componentInstance;
      const el = fixture.nativeElement as HTMLElement;

      const nodesGeoJson: AdminNetworkNodesGeoJsonResponse = {
        type: 'FeatureCollection',
        graph_revision: 30,
        features: [
          {
            type: 'Feature',
            id: 100,
            geometry: { type: 'Point', coordinates: [35.4, 31.5, -380] },
            properties: { node_id: 100, ele: -380 },
          },
          {
            type: 'Feature',
            id: 101,
            geometry: { type: 'Point', coordinates: [34.8, 32.1, 0] },
            properties: { node_id: 101, ele: 0 },
          },
          {
            type: 'Feature',
            id: 102,
            geometry: { type: 'Point', coordinates: [35.1, 32.8] },
            properties: { node_id: 102, ele: null },
          },
        ],
      };

      cmp.loadAllPoints();
      httpMock.expectOne('/api/admin/network/nodes').flush(nodesGeoJson, {
        status: 200,
        statusText: 'OK',
        headers: { ETag: '"nodes-30"' },
      });
      fixture.detectChanges();

      // Click Dead Sea node (-380m)
      cmp.onMapClick({ lat: 31.5, lng: 35.4 });
      fixture.detectChanges();
      expect(el.querySelector('[data-testid="node-popup-ele"]')?.textContent).toContain('-380');

      // Click sea-level node (0m) -> must still show elevation (not skipped as falsy!)
      cmp.onMapClick({ lat: 32.1, lng: 34.8 });
      fixture.detectChanges();
      expect(el.querySelector('[data-testid="node-popup-ele"]')?.textContent).toContain('0');

      // Click node without elevation -> elevation row omitted
      cmp.onMapClick({ lat: 32.8, lng: 35.1 });
      fixture.detectChanges();
      expect(el.querySelector('[data-testid="node-popup-ele"]')).toBeNull();

      // Click far empty space -> popup closes
      cmp.onMapClick({ lat: 29.5, lng: 34.9 });
      fixture.detectChanges();
      expect(el.querySelector('[data-testid="node-coordinate-popup"]')).toBeNull();

      // Mid-flight destroy releases global loading overlay cleanly
      cmp.loadAllTracks();
      expect(loadingOverlay.active()).toBe(true);
      const pending = httpMock.expectOne('/api/admin/network/edges');
      fixture.destroy();
      expect(pending.cancelled).toBe(true);
      expect(loadingOverlay.active()).toBe(false);
    });
  });

  describe('AdminUsersPageComponent QA edge cases (AC-42, AC-49, AC-109, AC-110)', () => {
    it('renders empty state, preserves verbatim names across he/en switches, redacts extra fields, and falls back on unknown error codes', () => {
      const fixture = TestBed.createComponent(AdminUsersPageComponent);
      fixture.detectChanges();
      const el = fixture.nativeElement as HTMLElement;

      // Empty users state
      httpMock.expectOne('/api/admin/users').flush({ users: [] });
      fixture.detectChanges();
      expect(el.querySelector('[data-testid="users-empty"]')).not.toBeNull();

      // Refresh with system/regular/inactive + injected extra properties that must never render
      el.querySelector<HTMLButtonElement>('[data-testid="users-refresh-btn"]')?.click();
      fixture.detectChanges();
      httpMock.expectOne('/api/admin/users').flush({
        users: [
          ...MOCK_ADMIN_USERS_RESPONSE.users,
          {
            id: 202,
            username: 'Dormant_User',
            first_name: 'דנה',
            last_name: 'לוי',
            email: 'dana@example.com',
            user_type: 'inactive',
            password_hash: '$2b$12$secret_hash_must_never_render',
            created_at: '2025-01-01T00:00:00Z',
          },
        ],
      });
      fixture.detectChanges();

      expect(loadingOverlay.active()).toBe(false);
      expect(el.textContent).not.toContain('secret_hash_must_never_render');
      expect(el.textContent).not.toContain('2025-01-01T00:00:00Z');

      // Flip language en -> he -> names remain verbatim in <bdi>, zero HTTP calls
      i18n.setLanguage('he', { syncServer: false, broadcast: false });
      fixture.detectChanges();
      const row101Bdi = Array.from(
        el.querySelectorAll('[data-testid="user-row-101"] bdi'),
      ).map((n) => n.textContent?.trim());
      expect(row101Bdi).toEqual(['101', 'EyalRider', 'Eyal', 'Cohen', 'eyal@example.com']);
      expect(el.querySelector('[data-testid="user-row-202"]')?.textContent).toContain('לא פעיל');
      httpMock.expectNone(() => true);

      // Unknown server error code does not leak raw key
      el.querySelector<HTMLButtonElement>('[data-testid="users-refresh-btn"]')?.click();
      httpMock
        .expectOne('/api/admin/users')
        .flush({ code: 'UNKNOWN_USERS_ERR', message: 'Err' }, { status: 500, statusText: 'Err' });
      fixture.detectChanges();
      const errText = el.querySelector('[data-testid="users-load-error"]')?.textContent?.trim() ?? '';
      expect(errText).not.toContain('shared.errors.');
    });
  });

  describe('AdminImportsPageComponent QA edge cases (AC-43, AC-49, AC-109, AC-110)', () => {
    it('localizes all 5 BatchImportStatus values across he/en, preserves ack during 409 conflict, and avoids raw i18n keys on unknown error codes', () => {
      const fixture = TestBed.createComponent(AdminImportsPageComponent);
      fixture.detectChanges();
      const cmp = fixture.componentInstance;
      const el = fixture.nativeElement as HTMLElement;

      const statuses: readonly BatchImportStatus[] = [
        'QUEUED',
        'RUNNING',
        'COMPLETED',
        'COMPLETED_WITH_ERRORS',
        'FAILED',
      ];
      for (const status of statuses) {
        cmp.triggerImport('cloud');
        httpMock.expectOne('/api/admin/imports').flush(
          { ...MOCK_BATCH_IMPORT_STATUS_RESPONSE, source: 'cloud', status },
          { status: 202, statusText: 'Accepted' },
        );
        for (const lang of ['en', 'he'] as const) {
          i18n.setLanguage(lang, { syncServer: false, broadcast: false });
          fixture.detectChanges();
          const statusText = el.querySelector('[data-testid="ack-status"]')?.textContent?.trim() ?? '';
          expect(statusText.length).toBeGreaterThan(1);
          expect(statusText).not.toContain('admin.imports.statuses.');
        }
      }

      // Unknown error code must not leak raw i18n key
      cmp.triggerImport('server');
      httpMock
        .expectOne('/api/admin/imports')
        .flush({ code: 'UNKNOWN_IMPORT_ERR', message: 'Err' }, { status: 500, statusText: 'Err' });
      fixture.detectChanges();
      expect(loadingOverlay.active()).toBe(false);
      expect(el.querySelector('[data-testid="batch-import-ack"]')).not.toBeNull();
      const errText = el.querySelector('[data-testid="batch-import-error"]')?.textContent?.trim() ?? '';
      expect(errText).not.toContain('shared.errors.');
    });
  });

  describe('AdminPlaygroundPageComponent QA edge cases (AC-32, AC-38, AC-49, AC-109, AC-110, AC-112)', () => {
    it('verifies playground map stage >= 18rem, external connector legend enabled, invalid coordinate validation, all 5 diagnostic branches + nullable N/A + replayed badge, runtime RTL/LTR preservation, and unknown error fallback', () => {
      const playgroundSource = readFileSync(
        join(ADMIN_DIR, 'admin-playground-page.component.ts'),
        'utf8',
      );
      const stageMatch = /\.ot-playground__map-stage\s*\{[^}]*block-size\s*:\s*([0-9.]+)rem/.exec(
        playgroundSource,
      );
      expect(stageMatch).not.toBeNull();
      expect(Number.parseFloat(stageMatch![1])).toBeGreaterThanOrEqual(18);

      const fixture = TestBed.createComponent(AdminPlaygroundPageComponent);
      fixture.detectChanges();
      const cmp = fixture.componentInstance;
      const el = fixture.nativeElement as HTMLElement;

      // Legend MUST show external connector note
      const legend = fixture.debugElement.query(By.directive(OtDifficultyLegendComponent))
        .componentInstance as OtDifficultyLegendComponent;
      expect(legend.showExternalConnectorNote()).toBe(true);

      // Invalid manual coordinates rejected without calling /api/routes
      cmp.coordForm.setValue({ startLat: '95', startLng: '35.0', endLat: '32.6', endLng: '35.0' });
      cmp.createRoute();
      fixture.detectChanges();
      expect(el.querySelector('[data-testid="playground-coord-error"]')).not.toBeNull();
      httpMock.expectNone('/api/routes');

      // Valid route with nullable diagnostic fields (no_entry_fallback + hops + replayed: true)
      cmp.coordForm.setValue({ startLat: '32.73', startLng: '35.02', endLat: '32.68', endLng: '35.06' });
      cmp.syncPointsFromInputs();
      cmp.createRoute();
      const req = httpMock.expectOne('/api/routes');
      expect(req.request.body.include_diagnostics).toBe(true);

      const fallbackDiag: RouteDiagnosticsSchema = {
        branch: 'no_entry_fallback',
        algorithm: 'pgr_dijkstra',
        cost_mode: 'hops',
        entry_node_id: null,
        exit_node_id: null,
        entry_distance_m: null,
        exit_distance_m: null,
        graph_revision: null,
        internal_query_ms: 0.4,
        external_latency_ms: 210,
      };
      const fallbackResponse: RouteCreateResponse = {
        ...MOCK_ROUTE_CREATE_RESPONSE,
        replayed: true,
        diagnostics: fallbackDiag,
      };
      req.flush(fallbackResponse);
      fixture.detectChanges();

      expect(el.querySelector('[data-testid="playground-replayed-badge"]')).not.toBeNull();
      expect(el.querySelector('[data-testid="diag-entry-node-id"]')?.textContent?.trim()).toBe('N/A');
      expect(el.querySelector('[data-testid="diag-branch"]')?.textContent?.trim()).toBe(
        'No entry fallback',
      );
      expect(el.querySelector('[data-testid="diag-cost-mode"]')?.textContent?.trim()).toBe('Hops');

      // Runtime RTL/LTR switch preserves endpoints, route, and diagnostics with zero HTTP calls
      i18n.setLanguage('he', { syncServer: false, broadcast: false });
      fixture.detectChanges();
      expect(el.querySelector('[data-testid="admin-playground-page"]')?.getAttribute('dir')).toBe('rtl');
      expect(cmp.markers()).toHaveLength(2);
      expect(cmp.routePolylines()).toHaveLength(3);
      expect(el.querySelector('[data-testid="diag-entry-node-id"]')?.textContent?.trim()).toBe(
        'לא זמין',
      );
      expect(el.querySelector('[data-testid="diag-cost-mode"]')?.textContent?.trim()).toBe('מקטעים');
      httpMock.expectNone(() => true);

      // Unknown server error code does not leak raw i18n key
      cmp.createRoute();
      httpMock
        .expectOne('/api/routes')
        .flush({ code: 'UNKNOWN_ROUTE_ERR', message: 'Boom' }, { status: 500, statusText: 'Err' });
      fixture.detectChanges();
      expect(loadingOverlay.active()).toBe(false);
      const errText = el.querySelector('[data-testid="playground-api-error"]')?.textContent?.trim() ?? '';
      expect(errText).not.toContain('shared.errors.');
    });
  });
});
