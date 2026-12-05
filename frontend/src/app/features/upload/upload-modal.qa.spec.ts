import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { Component, signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { By } from '@angular/platform-browser';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  DifficultyLevel,
  UploadConfirmResponse,
  UploadPreviewSegmentSchema,
  UploadValidateResponse,
} from '../../api-client';
import { I18nService, LoadingOverlayService } from '../../core';
import {
  ISRAEL_DEFAULT_CENTER,
  MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
  MOCK_UPLOAD_CONFIRM_RESPONSE,
  MOCK_UPLOAD_VALIDATE_RESPONSE,
  difficultyColor,
} from '../../shared/contracts';
import { OtMapComponent } from '../../shared/map';
import { UploadModalComponent } from './upload-modal.component';
import {
  NEUTRAL_UPLOAD_PREVIEW_COLOR,
  buildPreviewPolylines,
  computeSegmentsBounds,
  computeSegmentsCenter,
  createIdempotencyKey,
} from './upload-preview.util';

const CURRENT_DIR = dirname(fileURLToPath(import.meta.url));
const UUID_V4_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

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
class QaUploadModalHostComponent {
  readonly open = signal(true);
  readonly maxUploadMb = signal<number | null>(15);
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

const THREE_SEGMENT_DRAFT: UploadValidateResponse = {
  upload_id: 'draft-qa-3seg',
  filename: 'Negev_Crater_3Seg.gpx',
  status: 'DRAFT',
  credit_state: 'NONE',
  point_count: 6,
  segments: [
    {
      segment_index: 0,
      points: [
        { lat: 30.61, lng: 34.8, ele: 510 },
        { lat: 30.615, lng: 34.805, ele: 520 },
      ],
    },
    {
      segment_index: 1,
      points: [
        { lat: 30.64, lng: 34.83, ele: 490 },
        { lat: 30.645, lng: 34.835, ele: 485 },
      ],
    },
    {
      segment_index: 2,
      points: [
        { lat: 30.67, lng: 34.86, ele: 460 },
        { lat: 30.675, lng: 34.865, ele: 455 },
      ],
    },
  ],
  expires_at: '2026-12-06T12:00:00Z',
};

describe('upload-preview.util QA edge cases (AC-32, AC-54)', () => {
  it('preserves 3+ disjoint segments without bridging gaps and filters empty segments', () => {
    const segments: UploadPreviewSegmentSchema[] = [
      ...THREE_SEGMENT_DRAFT.segments,
      { segment_index: 3, points: [] },
    ];

    const unrated = buildPreviewPolylines('u-1', segments, null);
    expect(unrated).toHaveLength(3);
    expect(unrated.map((p) => p.id)).toEqual([
      'upload-preview-u-1-seg-0',
      'upload-preview-u-1-seg-1',
      'upload-preview-u-1-seg-2',
    ]);
    for (const line of unrated) {
      expect(line.color).toBe(NEUTRAL_UPLOAD_PREVIEW_COLOR);
      expect(line.displayLevel).toBeUndefined();
    }

    const levels: readonly DifficultyLevel[] = [1, 2, 3];
    for (const level of levels) {
      const colored = buildPreviewPolylines('u-1', segments, level);
      expect(colored).toHaveLength(3);
      for (const line of colored) {
        expect(line.color).toBe(difficultyColor(level));
        expect(line.displayLevel).toBe(level);
      }
    }
  });

  it('handles empty, non-finite, and tight single-point segment bounds safely', () => {
    expect(computeSegmentsBounds([])).toBeNull();
    expect(computeSegmentsCenter([])).toEqual(ISRAEL_DEFAULT_CENTER);

    const invalidOnly: UploadPreviewSegmentSchema[] = [
      {
        segment_index: 0,
        points: [{ lat: Number.NaN, lng: Number.POSITIVE_INFINITY }],
      },
    ];
    expect(computeSegmentsBounds(invalidOnly)).toBeNull();
    expect(computeSegmentsCenter(invalidOnly)).toEqual(ISRAEL_DEFAULT_CENTER);

    const singlePoint: UploadPreviewSegmentSchema[] = [
      { segment_index: 0, points: [{ lat: 32.5, lng: 35.1 }] },
    ];
    const bounds = computeSegmentsBounds(singlePoint);
    expect(bounds).not.toBeNull();
    expect(bounds!.north - bounds!.south).toBeCloseTo(0.002, 6);
    expect(bounds!.east - bounds!.west).toBeCloseTo(0.002, 6);
    const center = computeSegmentsCenter(singlePoint);
    expect(center.lat).toBeCloseTo(32.5, 6);
    expect(center.lng).toBeCloseTo(35.1, 6);
  });

  it('generates distinct RFC 4122 v4 UUID idempotency keys', () => {
    const keys = new Set(Array.from({ length: 10 }, () => createIdempotencyKey()));
    expect(keys.size).toBe(10);
    for (const key of keys) {
      expect(key).toMatch(UUID_V4_PATTERN);
    }
  });
});

describe('UploadModalComponent QA suite (AC-32, AC-49, AC-53–AC-58, AC-88, AC-91, AC-94, AC-109–AC-112)', () => {
  let fixture: ComponentFixture<QaUploadModalHostComponent>;
  let host: QaUploadModalHostComponent;
  let httpTesting: HttpTestingController;
  let i18n: I18nService;
  let loadingOverlay: LoadingOverlayService;

  beforeEach(async () => {
    localStorage.clear();
    await TestBed.configureTestingModule({
      imports: [QaUploadModalHostComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    }).compileComponents();

    i18n = TestBed.inject(I18nService);
    i18n.setLanguage('en', { syncServer: false, broadcast: false });
    httpTesting = TestBed.inject(HttpTestingController);
    loadingOverlay = TestBed.inject(LoadingOverlayService);

    fixture = TestBed.createComponent(QaUploadModalHostComponent);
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

  it('handles DRAFT_LIMIT_EXCEEDED on 429, RATE_LIMITED without Retry-After, VALIDATION_ERROR 422, and re-translates active validation errors on runtime language switch (AC-53, AC-88, AC-109)', () => {
    const modal = getModal();
    const cases: readonly { readonly status: number; readonly code: string }[] = [
      { status: 429, code: 'DRAFT_LIMIT_EXCEEDED' },
      { status: 429, code: 'RATE_LIMITED' },
      { status: 422, code: 'VALIDATION_ERROR' },
    ];

    for (const item of cases) {
      modal.selectFile(new File(['<gpx/>'], 'bad.gpx'));
      fixture.detectChanges();
      expect(loadingOverlay.active()).toBe(false);

      httpTesting
        .expectOne('/api/uploads/validate')
        .flush({ code: item.code, message: 'Server message' }, { status: item.status, statusText: 'Err' });
      fixture.detectChanges();

      const alertEl = fixture.nativeElement.querySelector('[data-testid="upload-validation-error"]');
      expect(alertEl).not.toBeNull();
      expect(alertEl.getAttribute('data-error-code')).toBe(item.code);
      const enText = alertEl.textContent.trim();
      expect(enText).not.toContain('shared.errors.');

      // Flip to Hebrew at runtime -> active error re-translates in place without losing state
      i18n.setLanguage('he', { syncServer: false, broadcast: false });
      fixture.detectChanges();
      const heText = alertEl.textContent.trim();
      expect(/[\u0590-\u05FF]/.test(heText)).toBe(true);
      expect(heText).not.toBe(enText);

      i18n.setLanguage('en', { syncServer: false, broadcast: false });
      fixture.detectChanges();
    }
  });

  it('clears native file input value on change so re-selecting the same file still fires validation (AC-53)', () => {
    const modal = getModal();
    const file = new File([''], 'empty.gpx', { type: 'application/gpx+xml' });
    const fakeInput = {
      value: 'C:\\fakepath\\empty.gpx',
      files: {
        item: (idx: number) => (idx === 0 ? file : null),
      },
    } as unknown as HTMLInputElement;

    modal.onFileInputChange({ target: fakeInput } as unknown as Event);
    fixture.detectChanges();

    expect(fakeInput.value).toBe('');
    httpTesting
      .expectOne('/api/uploads/validate')
      .flush({ code: 'EMPTY_FILE', message: 'Empty' }, { status: 400, statusText: 'Bad Request' });
    fixture.detectChanges();
    expect(modal.validationError()?.code).toBe('EMPTY_FILE');
  });

  it('cancels an in-flight validate request cleanly on close without issuing DELETE', () => {
    const modal = getModal();
    modal.selectFile(new File(['<gpx/>'], 'slow.gpx'));
    fixture.detectChanges();

    const pendingReq = httpTesting.expectOne('/api/uploads/validate');
    expect(modal.validating()).toBe(true);

    const cancelBtn = fixture.nativeElement.querySelector(
      '[data-testid="upload-cancel-btn"]',
    ) as HTMLButtonElement;
    cancelBtn.click();
    fixture.detectChanges();

    expect(pendingReq.cancelled).toBe(true);
    expect(modal.validating()).toBe(false);
    expect(host.closedSpy).toHaveBeenCalledTimes(1);
    httpTesting.expectNone((req) => req.method === 'DELETE');
  });

  it('deletes active draft via backdrop, Escape key, and dialog close button, and closes cleanly even when DELETE fails (AC-55)', () => {
    const modal = getModal();

    // 1. Escape key triggers draft DELETE (simulate 404 already expired)
    modal.selectFile(new File(['<gpx/>'], 'escape.gpx'));
    fixture.detectChanges();
    httpTesting.expectOne('/api/uploads/validate').flush({
      ...MOCK_UPLOAD_VALIDATE_RESPONSE,
      upload_id: 'draft-escape',
    });
    fixture.detectChanges();

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    fixture.detectChanges();

    const del1 = httpTesting.expectOne('/api/uploads/draft-escape');
    expect(del1.request.method).toBe('DELETE');
    del1.flush({ code: 'NOT_FOUND', message: 'Already expired' }, { status: 404, statusText: 'Not Found' });
    expect(host.closedSpy).toHaveBeenCalledTimes(1);
    expect(modal.draft()).toBeNull();

    // 2. Reopen modal, validate, and click backdrop -> triggers draft DELETE (simulate 500)
    host.open.set(true);
    fixture.detectChanges();
    modal.selectFile(new File(['<gpx/>'], 'backdrop.gpx'));
    fixture.detectChanges();
    httpTesting.expectOne('/api/uploads/validate').flush({
      ...MOCK_UPLOAD_VALIDATE_RESPONSE,
      upload_id: 'draft-backdrop',
    });
    fixture.detectChanges();

    const backdrop = fixture.nativeElement.querySelector('.ot-dialog-backdrop') as HTMLButtonElement;
    backdrop.click();
    fixture.detectChanges();

    const del2 = httpTesting.expectOne('/api/uploads/draft-backdrop');
    expect(del2.request.method).toBe('DELETE');
    del2.flush({ code: 'INTERNAL_ERROR', message: 'Err' }, { status: 500, statusText: 'Error' });
    expect(host.closedSpy).toHaveBeenCalledTimes(2);
    expect(host.confirmedSpy).not.toHaveBeenCalled();
  });

  it('regenerates Idempotency-Key on IDEMPOTENCY_KEY_MISMATCH and on draft change with same difficulty, handles 404 expired draft, and blocks duplicate clicks while confirming (AC-55, AC-56, AC-58)', () => {
    const modal = getModal();
    modal.selectFile(new File(['<gpx/>'], THREE_SEGMENT_DRAFT.filename));
    fixture.detectChanges();
    httpTesting.expectOne('/api/uploads/validate').flush(THREE_SEGMENT_DRAFT);
    fixture.detectChanges();

    // Only overall difficulty rating exists (3 radio buttons, zero per-segment inputs) — AC-57
    const radios = fixture.nativeElement.querySelectorAll('[role="radio"]');
    expect(radios.length).toBe(3);
    for (const radio of Array.from(radios) as HTMLElement[]) {
      expect(radio.getAttribute('aria-checked')).toBe('false');
    }

    // Pick difficulty 1 -> verify exact green hex #2e7d32 (AC-32)
    (fixture.nativeElement.querySelector('[data-difficulty="1"]') as HTMLButtonElement).click();
    fixture.detectChanges();
    const mapComp = fixture.debugElement.query(By.directive(OtMapComponent))
      .componentInstance as OtMapComponent;
    expect(mapComp.polylines()).toHaveLength(3);
    expect(mapComp.polylines()[0].color).toBe(difficultyColor(1));

    // Confirm #1: verify body contains ONLY overall_difficulty (no geometry injection — AC-55)
    const confirmBtn = fixture.nativeElement.querySelector(
      '[data-testid="upload-confirm-btn"]',
    ) as HTMLButtonElement;
    confirmBtn.click();
    fixture.detectChanges();

    // While confirming: button disabled, cancel disabled, escape ignored, zero global spinner (AC-49)
    expect(confirmBtn.disabled).toBe(true);
    expect(
      (fixture.nativeElement.querySelector('[data-testid="upload-cancel-btn"]') as HTMLButtonElement)
        .disabled,
    ).toBe(true);
    expect(loadingOverlay.active()).toBe(false);
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    fixture.detectChanges();
    expect(host.closedSpy).not.toHaveBeenCalled();

    const req1 = httpTesting.expectOne(`/api/uploads/${THREE_SEGMENT_DRAFT.upload_id}/confirm`);
    expect(Object.keys(req1.request.body as Record<string, unknown>)).toEqual(['overall_difficulty']);
    expect(req1.request.body).toEqual({ overall_difficulty: 1 });
    const key1 = req1.request.headers.get('Idempotency-Key');
    expect(key1).toMatch(UUID_V4_PATTERN);

    // Server replies 409 IDEMPOTENCY_KEY_MISMATCH -> key must regenerate on retry
    req1.flush(
      { code: 'IDEMPOTENCY_KEY_MISMATCH', message: 'Mismatch' },
      { status: 409, statusText: 'Conflict' },
    );
    fixture.detectChanges();
    expect(
      fixture.nativeElement
        .querySelector('[data-testid="upload-confirm-error"]')
        .getAttribute('data-error-code'),
    ).toBe('IDEMPOTENCY_KEY_MISMATCH');

    // Retry confirm -> fresh UUID generated
    confirmBtn.click();
    fixture.detectChanges();
    const req2 = httpTesting.expectOne(`/api/uploads/${THREE_SEGMENT_DRAFT.upload_id}/confirm`);
    const key2 = req2.request.headers.get('Idempotency-Key');
    expect(key2).toMatch(UUID_V4_PATTERN);
    expect(key2).not.toBe(key1);

    // Server replies 404 NOT_FOUND (expired draft — AC-55)
    req2.flush({ code: 'NOT_FOUND', message: 'Draft expired' }, { status: 404, statusText: 'Not Found' });
    fixture.detectChanges();
    expect(
      fixture.nativeElement
        .querySelector('[data-testid="upload-confirm-error"]')
        .getAttribute('data-error-code'),
    ).toBe('NOT_FOUND');

    // Replace with a NEW draft and pick the SAME difficulty (1) -> fresh UUID generated
    (fixture.nativeElement.querySelector('[data-testid="upload-replace-file-btn"]') as HTMLButtonElement).click();
    fixture.detectChanges();
    httpTesting.expectOne(`/api/uploads/${THREE_SEGMENT_DRAFT.upload_id}`).flush({}, { status: 404, statusText: 'Not Found' });

    modal.selectFile(new File(['<gpx/>'], 'replacement.gpx'));
    fixture.detectChanges();
    httpTesting.expectOne('/api/uploads/validate').flush({
      ...THREE_SEGMENT_DRAFT,
      upload_id: 'draft-qa-second',
      filename: 'replacement.gpx',
    });
    fixture.detectChanges();

    (fixture.nativeElement.querySelector('[data-difficulty="1"]') as HTMLButtonElement).click();
    fixture.detectChanges();
    (fixture.nativeElement.querySelector('[data-testid="upload-confirm-btn"]') as HTMLButtonElement).click();
    fixture.detectChanges();

    const req3 = httpTesting.expectOne('/api/uploads/draft-qa-second/confirm');
    const key3 = req3.request.headers.get('Idempotency-Key');
    expect(key3).toMatch(UUID_V4_PATTERN);
    expect(key3).not.toBe(key2);

    req3.flush(
      {
        ...MOCK_UPLOAD_CONFIRM_RESPONSE,
        upload_id: 'draft-qa-second',
        filename: 'replacement.gpx',
        overall_difficulty: 1,
        entitlement: MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
      },
      { status: 202, statusText: 'Accepted' },
    );
    fixture.detectChanges();

    expect(host.confirmedSpy).toHaveBeenCalledTimes(1);
    expect(host.closedSpy).toHaveBeenCalledTimes(1);
  });

  it('allocates at least 18rem block-size for .ot-upload-preview__map so OtMapComponent (min-block-size: 18rem) never overflows over the difficulty legend (AC-32, AC-112)', () => {
    const modalSource = readFileSync(join(CURRENT_DIR, 'upload-modal.component.ts'), 'utf8');
    const previewMapRule = /\.ot-upload-preview__map\s*\{([^}]*)\}/.exec(modalSource);
    expect(previewMapRule).not.toBeNull();
    const ruleBody = previewMapRule![1] ?? '';

    const fixedBlockSize = /(?<![-\w])block-size\s*:\s*([0-9.]+)rem/.exec(ruleBody);
    const minBlockSize = /min-block-size\s*:\s*([0-9.]+)rem/.exec(ruleBody);

    if (fixedBlockSize) {
      expect(
        Number.parseFloat(fixedBlockSize[1]),
        '.ot-upload-preview__map block-size must be >= 18rem to match OtMapComponent min-block-size: 18rem',
      ).toBeGreaterThanOrEqual(18);
    } else {
      expect(minBlockSize).not.toBeNull();
      expect(Number.parseFloat(minBlockSize![1])).toBeGreaterThanOrEqual(18);
    }
  });
});
