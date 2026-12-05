import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { LoadingOverlayService } from '../../core';
import { MOCK_ADMIN_CONFIG_RESPONSE } from '../../shared/contracts';
import { AdminConfigPageComponent } from './admin-config-page.component';

describe('AdminConfigPageComponent (AC-46, AC-47, AC-49, AC-77)', () => {
  let httpMock: HttpTestingController;
  let loadingOverlay: LoadingOverlayService;

  beforeEach(() => {
    localStorage.clear();
    TestBed.configureTestingModule({
      imports: [AdminConfigPageComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    httpMock = TestBed.inject(HttpTestingController);
    loadingOverlay = TestBed.inject(LoadingOverlayService);
  });

  afterEach(() => {
    httpMock.verify();
    loadingOverlay.reset();
  });

  function createLoadedFixture() {
    const fixture = TestBed.createComponent(AdminConfigPageComponent);
    fixture.detectChanges();
    expect(loadingOverlay.active()).toBe(false);

    httpMock.expectOne('/api/admin/config').flush(MOCK_ADMIN_CONFIG_RESPONSE);
    fixture.detectChanges();
    return fixture;
  }

  it('loads all 5 settings without triggering global loading overlay and exposes zero secrets', () => {
    const fixture = createLoadedFixture();
    const el = fixture.nativeElement as HTMLElement;

    expect(loadingOverlay.active()).toBe(false);
    expect(fixture.componentInstance.form.controls.min_required_tracks.value).toBe('1');
    expect(fixture.componentInstance.form.controls.point_simplification_distance_m.value).toBe('20');
    expect(fixture.componentInstance.form.controls.node_snap_radius_m.value).toBe('20');
    expect(fixture.componentInstance.form.controls.free_route_creations.value).toBe('0');
    expect(fixture.componentInstance.form.controls.rejected_track_grace_period_hours.value).toBe('24');

    const text = el.textContent ?? '';
    expect(text).not.toMatch(/api_key|secret|password|smtp|postgres/i);
  });

  it('saves valid updates for all 5 fields without global spinner and displays success feedback (AC-46, AC-49, AC-77)', () => {
    const fixture = createLoadedFixture();
    const cmp = fixture.componentInstance;

    cmp.form.setValue({
      min_required_tracks: '3',
      point_simplification_distance_m: '10.5',
      node_snap_radius_m: '12.5',
      free_route_creations: '2',
      rejected_track_grace_period_hours: '48',
    });
    fixture.detectChanges();

    cmp.onSubmit();
    expect(loadingOverlay.active()).toBe(false);
    expect(cmp.saving()).toBe(true);

    const req = httpMock.expectOne('/api/admin/config');
    expect(req.request.method).toBe('PUT');
    expect(req.request.body).toEqual({
      min_required_tracks: 3,
      point_simplification_distance_m: 10.5,
      node_snap_radius_m: 12.5,
      free_route_creations: 2,
      rejected_track_grace_period_hours: 48,
    });

    req.flush({
      ...req.request.body,
      updated_at: '2026-12-05T19:00:00Z',
      updated_by: 1,
    });
    fixture.detectChanges();

    expect(cmp.saving()).toBe(false);
    expect(cmp.saveSuccess()).toBe(true);
    expect(cmp.savedConfig()?.node_snap_radius_m).toBe(12.5);
    expect(
      (fixture.nativeElement as HTMLElement).querySelector('[data-testid="config-save-success"]'),
    ).not.toBeNull();
  });

  it('rejects invalid values client-side across all 5 bounds (0, -1, -2, abc, NaN, non-integers, > max) without calling API (AC-47, AC-77)', () => {
    const fixture = createLoadedFixture();
    const cmp = fixture.componentInstance;

    const invalidCases: {
      field: keyof typeof cmp.form.controls;
      badValues: string[];
      expectedErrorKey: string;
    }[] = [
      {
        field: 'min_required_tracks',
        badValues: ['0', '-1', '1.5', 'abc', 'NaN', '10001', ''],
        expectedErrorKey: 'min_required_tracks',
      },
      {
        field: 'point_simplification_distance_m',
        badValues: ['0', '-5', 'abc', 'Infinity', '10000.1', ''],
        expectedErrorKey: 'point_simplification_distance_m',
      },
      {
        field: 'node_snap_radius_m',
        badValues: ['0', '-0.1', 'abc', 'NaN', '10001', ''],
        expectedErrorKey: 'node_snap_radius_m',
      },
      {
        field: 'free_route_creations',
        badValues: ['-2', '2.5', 'abc', '10001', ''],
        expectedErrorKey: 'free_route_creations',
      },
      {
        field: 'rejected_track_grace_period_hours',
        badValues: ['-1', 'abc', 'NaN', '8761', ''],
        expectedErrorKey: 'rejected_track_grace_period_hours',
      },
    ];

    for (const testCase of invalidCases) {
      for (const bad of testCase.badValues) {
        cmp.resetToSaved();
        cmp.form.controls[testCase.field].setValue(bad);
        cmp.onSubmit();
        fixture.detectChanges();

        expect(cmp.form.invalid, `${testCase.field}=${bad} should be invalid`).toBe(true);
        expect(cmp.getFieldError(testCase.field), `${testCase.field}=${bad} error`).not.toBeNull();
        expect(cmp.clientValidationBanner()).toBe(true);
        httpMock.expectNone('/api/admin/config');
      }
    }

    // Valid edge values pass
    cmp.form.setValue({
      min_required_tracks: '1',
      point_simplification_distance_m: '0.5',
      node_snap_radius_m: '10000',
      free_route_creations: '0',
      rejected_track_grace_period_hours: '8760',
    });
    expect(cmp.form.valid).toBe(true);
  });

  it('surfaces server validation error via ApiErrorService without mutating savedConfig (AC-47)', () => {
    const fixture = createLoadedFixture();
    const cmp = fixture.componentInstance;

    cmp.form.controls.min_required_tracks.setValue('5');
    cmp.onSubmit();

    const req = httpMock.expectOne('/api/admin/config');
    req.flush(
      { code: 'VALIDATION_ERROR', message: 'Invalid threshold' },
      { status: 422, statusText: 'Unprocessable Entity' },
    );
    fixture.detectChanges();

    expect(cmp.saveError()?.code).toBe('VALIDATION_ERROR');
    expect(cmp.saveSuccess()).toBe(false);
    expect(cmp.savedConfig()?.min_required_tracks).toBe(1);
    expect(
      (fixture.nativeElement as HTMLElement).querySelector('[data-testid="config-save-error"]'),
    ).not.toBeNull();

    cmp.resetToSaved();
    expect(cmp.form.controls.min_required_tracks.value).toBe('1');
  });
});
