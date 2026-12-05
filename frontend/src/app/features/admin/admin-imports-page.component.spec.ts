import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { LoadingOverlayService } from '../../core';
import { MOCK_BATCH_IMPORT_STATUS_RESPONSE } from '../../shared/contracts';
import { AdminImportsPageComponent } from './admin-imports-page.component';

describe('AdminImportsPageComponent (AC-43, AC-49)', () => {
  let httpMock: HttpTestingController;
  let loadingOverlay: LoadingOverlayService;

  beforeEach(() => {
    localStorage.clear();
    TestBed.configureTestingModule({
      imports: [AdminImportsPageComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    httpMock = TestBed.inject(HttpTestingController);
    loadingOverlay = TestBed.inject(LoadingOverlayService);
  });

  afterEach(() => {
    httpMock.verify();
    loadingOverlay.reset();
  });

  it('triggers server and cloud batch imports without global spinner, disables buttons while in flight, and shows 202 acknowledgement (AC-43, AC-49)', () => {
    const fixture = TestBed.createComponent(AdminImportsPageComponent);
    fixture.detectChanges();
    const el = fixture.nativeElement as HTMLElement;

    const serverBtn = el.querySelector<HTMLButtonElement>('[data-testid="import-server-btn"]');
    const cloudBtn = el.querySelector<HTMLButtonElement>('[data-testid="import-cloud-btn"]');

    serverBtn?.click();
    fixture.detectChanges();

    // AC-49: Batch import MUST NOT activate global loading overlay.
    expect(loadingOverlay.active()).toBe(false);
    expect(serverBtn?.disabled).toBe(true);
    expect(cloudBtn?.disabled).toBe(true);

    const req = httpMock.expectOne('/api/admin/imports');
    expect(req.request.method).toBe('POST');
    expect(req.request.body).toEqual({ source: 'server' });
    req.flush(MOCK_BATCH_IMPORT_STATUS_RESPONSE, { status: 202, statusText: 'Accepted' });
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(false);
    expect(serverBtn?.disabled).toBe(false);
    expect(el.querySelector('[data-testid="batch-import-ack"]')).not.toBeNull();
    expect(el.querySelector('[data-testid="ack-batch-id"]')?.textContent?.trim()).toBe(
      MOCK_BATCH_IMPORT_STATUS_RESPONSE.batch_id,
    );

    // Trigger cloud import as well
    cloudBtn?.click();
    fixture.detectChanges();
    expect(loadingOverlay.active()).toBe(false);

    const cloudReq = httpMock.expectOne('/api/admin/imports');
    expect(cloudReq.request.body).toEqual({ source: 'cloud' });
    cloudReq.flush(
      { ...MOCK_BATCH_IMPORT_STATUS_RESPONSE, source: 'cloud', status: 'RUNNING' },
      { status: 202, statusText: 'Accepted' },
    );
    fixture.detectChanges();

    expect(fixture.componentInstance.acknowledgement()?.source).toBe('cloud');
  });

  it('maps 409 BATCH_IMPORT_ALREADY_RUNNING cleanly via ApiErrorService without global spinner (AC-43, AC-49)', () => {
    const fixture = TestBed.createComponent(AdminImportsPageComponent);
    fixture.detectChanges();
    const el = fixture.nativeElement as HTMLElement;

    el.querySelector<HTMLButtonElement>('[data-testid="import-server-btn"]')?.click();
    fixture.detectChanges();

    httpMock.expectOne('/api/admin/imports').flush(
      { code: 'BATCH_IMPORT_ALREADY_RUNNING', message: 'Batch import already running' },
      { status: 409, statusText: 'Conflict' },
    );
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(false);
    expect(fixture.componentInstance.error()?.code).toBe('BATCH_IMPORT_ALREADY_RUNNING');
    expect(fixture.componentInstance.error()?.i18nKey).toBe(
      'shared.errors.BATCH_IMPORT_ALREADY_RUNNING',
    );
    expect(el.querySelector('[data-testid="batch-import-error"]')).not.toBeNull();
  });
});
