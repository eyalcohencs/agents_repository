import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { Component, signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { By } from '@angular/platform-browser';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { UploadConfirmResponse, UploadValidateResponse } from '../../api-client';
import { I18nService, LoadingOverlayService } from '../../core';
import {
  MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
  MOCK_UPLOAD_CONFIRM_RESPONSE,
  MOCK_UPLOAD_VALIDATE_RESPONSE,
  difficultyColor,
} from '../../shared/contracts';
import { OtMapComponent } from '../../shared/map';
import { OtDifficultyLegendComponent } from '../../shared/ui';
import { UploadModalComponent } from './upload-modal.component';
import { NEUTRAL_UPLOAD_PREVIEW_COLOR } from './upload-preview.util';

@Component({
  standalone: true,
  imports: [UploadModalComponent],
  template: `
    <ot-upload-modal
      [open]="open()"
      [maxUploadMb]="maxUploadMb()"
      (closed)="onClosed()"
      (confirmed)="onConfirmed($event)"
    />
  `,
})
class UploadModalHostComponent {
  readonly open = signal(true);
  readonly maxUploadMb = signal<number | null>(10);
  readonly closedSpy = vi.fn();
  readonly confirmedSpy = vi.fn<(response: UploadConfirmResponse) => void>();

  onClosed(): void {
    this.closedSpy();
    this.open.set(false);
  }

  onConfirmed(response: UploadConfirmResponse): void {
    this.confirmedSpy(response);
  }
}

const MULTI_SEGMENT_DRAFT: UploadValidateResponse = {
  upload_id: 'draft-multi-001',
  filename: 'My_Carmel_Trail_01.gpx',
  status: 'DRAFT',
  credit_state: 'NONE',
  point_count: 5,
  segments: [
    {
      segment_index: 0,
      points: [
        { lat: 32.725, lng: 35.024, ele: 295 },
        { lat: 32.72, lng: 35.028, ele: 280 },
      ],
    },
    {
      segment_index: 1,
      points: [
        { lat: 32.695, lng: 35.051, ele: 240 },
        { lat: 32.69, lng: 35.056, ele: 220 },
        { lat: 32.685, lng: 35.061, ele: 210 },
      ],
    },
  ],
  expires_at: '2026-12-06T12:00:00Z',
};

describe('UploadModalComponent (T-023: AC-53–AC-58, AC-88, AC-91, AC-94, AC-109–AC-110)', () => {
  let fixture: ComponentFixture<UploadModalHostComponent>;
  let host: UploadModalHostComponent;
  let httpTesting: HttpTestingController;
  let i18n: I18nService;
  let loadingOverlay: LoadingOverlayService;

  beforeEach(async () => {
    localStorage.clear();
    await TestBed.configureTestingModule({
      imports: [UploadModalHostComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    }).compileComponents();

    i18n = TestBed.inject(I18nService);
    i18n.setLanguage('en', { syncServer: false, broadcast: false });
    httpTesting = TestBed.inject(HttpTestingController);
    loadingOverlay = TestBed.inject(LoadingOverlayService);

    fixture = TestBed.createComponent(UploadModalHostComponent);
    host = fixture.componentInstance;
    fixture.detectChanges();
  });

  afterEach(() => {
    httpTesting.verify();
  });

  function getModal(): UploadModalComponent {
    return fixture.debugElement.query(By.directive(UploadModalComponent))
      .componentInstance as UploadModalComponent;
  }

  it('surfaces actionable validation errors across corrupt/invalid/quota files and lets user pick a valid replacement (AC-53, AC-88, AC-91)', () => {
    const modal = getModal();
    const errorCases: readonly { readonly status: number; readonly code: string; readonly retryAfter?: string }[] = [
      { status: 400, code: 'EMPTY_FILE' },
      { status: 400, code: 'UNSUPPORTED_FORMAT' },
      { status: 400, code: 'MALFORMED_XML' },
      { status: 400, code: 'UNSAFE_XML' },
      { status: 422, code: 'INVALID_COORDINATE' },
      { status: 422, code: 'DEGENERATE_GEOMETRY' },
      { status: 413, code: 'FILE_TOO_LARGE' },
      { status: 422, code: 'TOO_MANY_POINTS' },
      { status: 409, code: 'DRAFT_LIMIT_EXCEEDED' },
      { status: 503, code: 'STORAGE_FAILURE' },
      { status: 429, code: 'RATE_LIMITED', retryAfter: '45' },
    ];

    for (const testCase of errorCases) {
      const badFile = new File(['invalid'], 'bad-file.txt', { type: 'text/plain' });
      modal.selectFile(badFile);
      fixture.detectChanges();

      expect(loadingOverlay.active()).toBe(false);

      const req = httpTesting.expectOne('/api/uploads/validate');
      expect(req.request.method).toBe('POST');
      req.flush(
        { code: testCase.code, message: 'Server rejection' },
        {
          status: testCase.status,
          statusText: 'Error',
          headers: testCase.retryAfter ? { 'Retry-After': testCase.retryAfter } : undefined,
        },
      );
      fixture.detectChanges();

      const alertEl = fixture.nativeElement.querySelector('[data-testid="upload-validation-error"]');
      expect(alertEl).not.toBeNull();
      expect(alertEl.getAttribute('data-error-code')).toBe(testCase.code);
      expect(alertEl.textContent.trim().length).toBeGreaterThan(5);
      if (testCase.retryAfter) {
        expect(alertEl.textContent).toContain('45');
      }
      expect(modal.draft()).toBeNull();
    }

    // Selecting a valid replacement file succeeds cleanly and advances to Step 2
    const goodFile = new File(['<gpx></gpx>'], 'valid.gpx', { type: 'application/gpx+xml' });
    modal.selectFile(goodFile);
    fixture.detectChanges();

    const okReq = httpTesting.expectOne('/api/uploads/validate');
    okReq.flush(MOCK_UPLOAD_VALIDATE_RESPONSE);
    fixture.detectChanges();

    expect(modal.draft()?.upload_id).toBe(MOCK_UPLOAD_VALIDATE_RESPONSE.upload_id);
    expect(fixture.nativeElement.querySelector('[data-testid="upload-validation-error"]')).toBeNull();
    expect(fixture.nativeElement.querySelector('[data-testid="upload-step-preview"]')).not.toBeNull();
  });

  it('renders multi-segment preview as separate polylines without bridging gaps, fits bounds, preserves filename verbatim, and hides external connector note (AC-54, AC-57, AC-110)', async () => {
    const modal = getModal();
    modal.selectFile(new File(['<gpx/>'], MULTI_SEGMENT_DRAFT.filename));
    fixture.detectChanges();

    httpTesting.expectOne('/api/uploads/validate').flush(MULTI_SEGMENT_DRAFT);
    fixture.detectChanges();
    await Promise.resolve();
    fixture.detectChanges();

    // Filename preserved verbatim inside <bdi dir="ltr"> in both en and he
    const filenameEl = fixture.nativeElement.querySelector('[data-testid="upload-draft-filename"]');
    expect(filenameEl.tagName.toLowerCase()).toBe('bdi');
    expect(filenameEl.getAttribute('dir')).toBe('ltr');
    expect(filenameEl.textContent.trim()).toBe('My_Carmel_Trail_01.gpx');

    i18n.setLanguage('he', { syncServer: false, broadcast: false });
    fixture.detectChanges();
    expect(filenameEl.textContent.trim()).toBe('My_Carmel_Trail_01.gpx');
    i18n.setLanguage('en', { syncServer: false, broadcast: false });
    fixture.detectChanges();

    // Multi-segment gap preservation: 2 separate polylines with neutral initial color
    const mapComponent = fixture.debugElement.query(By.directive(OtMapComponent))
      .componentInstance as OtMapComponent;
    expect(mapComponent.polylines().length).toBe(2);
    expect(mapComponent.polylines()[0].points).toEqual(MULTI_SEGMENT_DRAFT.segments[0].points);
    expect(mapComponent.polylines()[1].points).toEqual(MULTI_SEGMENT_DRAFT.segments[1].points);
    expect(mapComponent.polylines()[0].color).toBe(NEUTRAL_UPLOAD_PREVIEW_COLOR);
    expect(mapComponent.polylines()[1].color).toBe(NEUTRAL_UPLOAD_PREVIEW_COLOR);

    expect(
      fixture.nativeElement.querySelector('[data-testid="upload-multi-segment-notice"]'),
    ).not.toBeNull();

    // Legend must hide external connector note
    const legend = fixture.debugElement.query(By.directive(OtDifficultyLegendComponent))
      .componentInstance as OtDifficultyLegendComponent;
    expect(legend.showExternalConnectorNote()).toBe(false);

    // Viewport was fitted around segment bounds
    const viewport = mapComponent.getViewport();
    expect(viewport).not.toBeNull();
    expect(viewport!.center.lat).toBeCloseTo((32.685 + 32.725) / 2, 2);
    expect(viewport!.center.lng).toBeCloseTo((35.024 + 35.061) / 2, 2);
  });

  it('requires explicit overall difficulty with no default, recolors preview, and manages Idempotency-Key reuse/regeneration across retries (AC-56, AC-58, AC-94)', () => {
    const modal = getModal();
    modal.selectFile(new File(['<gpx/>'], MULTI_SEGMENT_DRAFT.filename));
    fixture.detectChanges();
    httpTesting.expectOne('/api/uploads/validate').flush(MULTI_SEGMENT_DRAFT);
    fixture.detectChanges();

    // Confirm button is disabled until difficulty is explicitly selected
    const confirmBtn = fixture.nativeElement.querySelector(
      '[data-testid="upload-confirm-btn"]',
    ) as HTMLButtonElement;
    expect(modal.selectedDifficulty()).toBeNull();
    expect(confirmBtn.disabled).toBe(true);

    // Select difficulty 2 (Moderate) -> preview recolors and confirm unlocks
    const diff2Btn = fixture.nativeElement.querySelector(
      '[data-difficulty="2"]',
    ) as HTMLButtonElement;
    diff2Btn.click();
    fixture.detectChanges();

    expect(modal.selectedDifficulty()).toBe(2);
    expect(confirmBtn.disabled).toBe(false);
    const mapComponent = fixture.debugElement.query(By.directive(OtMapComponent))
      .componentInstance as OtMapComponent;
    expect(mapComponent.polylines()[0].color).toBe(difficultyColor(2));
    expect(mapComponent.polylines()[1].color).toBe(difficultyColor(2));

    // First confirm attempt fails transiently (503) -> captures Idempotency-Key
    confirmBtn.click();
    fixture.detectChanges();
    expect(loadingOverlay.active()).toBe(false);

    const req1 = httpTesting.expectOne(`/api/uploads/${MULTI_SEGMENT_DRAFT.upload_id}/confirm`);
    expect(req1.request.method).toBe('POST');
    expect(req1.request.body).toEqual({ overall_difficulty: 2 });
    const firstKey = req1.request.headers.get('Idempotency-Key');
    expect(firstKey).toMatch(/^[0-9a-f-]{36}$/i);
    req1.flush({ code: 'SERVICE_UNAVAILABLE', message: 'Temporary outage' }, { status: 503, statusText: 'Service Unavailable' });
    fixture.detectChanges();

    expect(fixture.nativeElement.querySelector('[data-testid="upload-confirm-error"]')).not.toBeNull();

    // Retry with SAME (upload_id, overall_difficulty) MUST reuse the exact same Idempotency-Key
    confirmBtn.click();
    fixture.detectChanges();
    const req2 = httpTesting.expectOne(`/api/uploads/${MULTI_SEGMENT_DRAFT.upload_id}/confirm`);
    expect(req2.request.headers.get('Idempotency-Key')).toBe(firstKey);
    req2.flush({ code: 'DUPLICATE_UPLOAD', message: 'Duplicate' }, { status: 409, statusText: 'Conflict' });
    fixture.detectChanges();

    const dupAlert = fixture.nativeElement.querySelector('[data-testid="upload-confirm-error"]');
    expect(dupAlert.getAttribute('data-error-code')).toBe('DUPLICATE_UPLOAD');

    // Changing difficulty MUST regenerate a fresh Idempotency-Key
    const diff3Btn = fixture.nativeElement.querySelector(
      '[data-difficulty="3"]',
    ) as HTMLButtonElement;
    diff3Btn.click();
    fixture.detectChanges();
    expect(mapComponent.polylines()[0].color).toBe(difficultyColor(3));

    confirmBtn.click();
    fixture.detectChanges();
    const req3 = httpTesting.expectOne(`/api/uploads/${MULTI_SEGMENT_DRAFT.upload_id}/confirm`);
    expect(req3.request.body).toEqual({ overall_difficulty: 3 });
    const secondKey = req3.request.headers.get('Idempotency-Key');
    expect(secondKey).toMatch(/^[0-9a-f-]{36}$/i);
    expect(secondKey).not.toBe(firstKey);

    const confirmResponse: UploadConfirmResponse = {
      ...MOCK_UPLOAD_CONFIRM_RESPONSE,
      upload_id: MULTI_SEGMENT_DRAFT.upload_id,
      filename: MULTI_SEGMENT_DRAFT.filename,
      overall_difficulty: 3,
      entitlement: MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
    };
    req3.flush(confirmResponse, { status: 202, statusText: 'Accepted' });
    fixture.detectChanges();

    expect(host.confirmedSpy).toHaveBeenCalledWith(confirmResponse);
    expect(host.closedSpy).toHaveBeenCalledTimes(1);
    expect(modal.draft()).toBeNull();
  });

  it('calls deleteUploadDraft best-effort on cancel and on replacing file so zero credit is awarded (AC-55)', () => {
    const modal = getModal();
    modal.selectFile(new File(['<gpx/>'], 'draft-1.gpx'));
    fixture.detectChanges();
    httpTesting.expectOne('/api/uploads/validate').flush({
      ...MOCK_UPLOAD_VALIDATE_RESPONSE,
      upload_id: 'draft-to-replace',
    });
    fixture.detectChanges();

    // Replace file triggers DELETE on previous draft and returns to Step 1
    const replaceBtn = fixture.nativeElement.querySelector(
      '[data-testid="upload-replace-file-btn"]',
    ) as HTMLButtonElement;
    replaceBtn.click();
    fixture.detectChanges();

    const deleteReplaced = httpTesting.expectOne('/api/uploads/draft-to-replace');
    expect(deleteReplaced.request.method).toBe('DELETE');
    deleteReplaced.flush({ upload_id: 'draft-to-replace', deleted: true });
    expect(modal.draft()).toBeNull();

    // Validate second draft then click Cancel
    modal.selectFile(new File(['<gpx/>'], 'draft-2.gpx'));
    fixture.detectChanges();
    httpTesting.expectOne('/api/uploads/validate').flush({
      ...MOCK_UPLOAD_VALIDATE_RESPONSE,
      upload_id: 'draft-to-cancel',
    });
    fixture.detectChanges();

    const cancelBtn = fixture.nativeElement.querySelector(
      '[data-testid="upload-cancel-btn"]',
    ) as HTMLButtonElement;
    cancelBtn.click();
    fixture.detectChanges();

    const deleteCancelled = httpTesting.expectOne('/api/uploads/draft-to-cancel');
    expect(deleteCancelled.request.method).toBe('DELETE');
    deleteCancelled.flush({ upload_id: 'draft-to-cancel', deleted: true });

    expect(host.confirmedSpy).not.toHaveBeenCalled();
    expect(host.closedSpy).toHaveBeenCalledTimes(1);
  });

  it('preserves active draft and difficulty selection across runtime he/en language toggles and surfaces 429 retry feedback (AC-88, AC-109)', () => {
    const modal = getModal();
    modal.selectFile(new File(['<gpx/>'], MULTI_SEGMENT_DRAFT.filename));
    fixture.detectChanges();
    httpTesting.expectOne('/api/uploads/validate').flush(MULTI_SEGMENT_DRAFT);
    fixture.detectChanges();

    const diff1Btn = fixture.nativeElement.querySelector('[data-difficulty="1"]') as HTMLButtonElement;
    diff1Btn.click();
    fixture.detectChanges();

    // Flip language to Hebrew and back -> draft & difficulty stay intact
    i18n.setLanguage('he', { syncServer: false, broadcast: false });
    fixture.detectChanges();
    expect(modal.draft()?.upload_id).toBe(MULTI_SEGMENT_DRAFT.upload_id);
    expect(modal.selectedDifficulty()).toBe(1);
    expect(
      fixture.nativeElement.querySelector('[data-testid="upload-confirm-btn"]').textContent.trim(),
    ).toBe('אישור העלאה');

    // Trigger 429 on confirm and verify localized Hebrew retry countdown
    const confirmBtn = fixture.nativeElement.querySelector(
      '[data-testid="upload-confirm-btn"]',
    ) as HTMLButtonElement;
    confirmBtn.click();
    fixture.detectChanges();

    httpTesting
      .expectOne(`/api/uploads/${MULTI_SEGMENT_DRAFT.upload_id}/confirm`)
      .flush(
        { code: 'RATE_LIMITED', message: 'Slow down' },
        { status: 429, statusText: 'Too Many Requests', headers: { 'Retry-After': '30' } },
      );
    fixture.detectChanges();

    const alert = fixture.nativeElement.querySelector('[data-testid="upload-confirm-error"]');
    expect(alert.getAttribute('data-error-code')).toBe('RATE_LIMITED');
    expect(alert.textContent).toContain('30');
  });
});
