import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { By } from '@angular/platform-browser';
import { ActivatedRoute, Router, convertToParamMap } from '@angular/router';
import { BehaviorSubject } from 'rxjs';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  ContributionLevelInfo,
  MyUploadItemSchema,
  MyUploadsResponse,
  RejectionCode,
  UploadConfirmResponse,
} from '../../api-client';
import { AuthStateService, I18nService, LoadingOverlayService } from '../../core';
import {
  MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
  MOCK_ENTITLEMENT_DENIED_RESPONSE,
  MOCK_UPLOAD_CONFIRM_RESPONSE,
  MOCK_UPLOAD_VALIDATE_RESPONSE,
} from '../../shared/contracts';
import { UploadModalComponent } from '../upload';
import {
  MY_TRACKS_POLL_INTERVAL_MS,
  MyTracksPageComponent,
} from './my-tracks-page.component';
import { MY_TRACKS_ROUTES } from './my-tracks.routes';

const EXPLORER_ZERO: ContributionLevelInfo = MOCK_ENTITLEMENT_DENIED_RESPONSE.contribution_level;

const EXPLORER_FIVE: ContributionLevelInfo = {
  level: 'Explorer',
  badge_key: 'explorer',
  active_count: 5,
  next_level: 'Adventurer',
  tracks_to_next: 1,
};

const ADVENTURER_SIX: ContributionLevelInfo = {
  level: 'Adventurer',
  badge_key: 'adventurer',
  active_count: 6,
  next_level: 'Trailblazer',
  tracks_to_next: 4,
};

describe('MyTracksPageComponent QA integration & edge cases (AC-49, AC-58, AC-61, AC-68, AC-73, AC-100–AC-102, AC-108–AC-112)', () => {
  let fixture: ComponentFixture<MyTracksPageComponent>;
  let component: MyTracksPageComponent;
  let httpTesting: HttpTestingController;
  let authState: AuthStateService;
  let i18n: I18nService;
  let loadingOverlay: LoadingOverlayService;
  let queryParamSubject: BehaviorSubject<ReturnType<typeof convertToParamMap>>;
  let navigateSpy: ReturnType<typeof vi.fn>;

  async function setup(
    initialQueryParams: Record<string, string> = {},
    language: 'he' | 'en' = 'en',
  ): Promise<void> {
    localStorage.clear();
    queryParamSubject = new BehaviorSubject(convertToParamMap(initialQueryParams));
    navigateSpy = vi.fn().mockResolvedValue(true);

    await TestBed.configureTestingModule({
      imports: [MyTracksPageComponent],
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: MY_TRACKS_POLL_INTERVAL_MS, useValue: 4500 },
        {
          provide: ActivatedRoute,
          useValue: { queryParamMap: queryParamSubject.asObservable() },
        },
        {
          provide: Router,
          useValue: { navigate: navigateSpy },
        },
      ],
    }).compileComponents();

    i18n = TestBed.inject(I18nService);
    i18n.setLanguage(language, { syncServer: false, broadcast: false });
    httpTesting = TestBed.inject(HttpTestingController);
    authState = TestBed.inject(AuthStateService);
    loadingOverlay = TestBed.inject(LoadingOverlayService);

    fixture = TestBed.createComponent(MyTracksPageComponent);
    component = fixture.componentInstance;
    fixture.detectChanges();
  }

  beforeEach(() => {
    vi.useRealTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
    httpTesting.verify();
  });

  it('completes integrated modal upload -> immediate entitlement unlock -> PENDING -> PROCESSING -> RETRY -> ACTIVE polling -> Explorer to Adventurer promotion with zero global spinner (AC-49, AC-58, AC-61, AC-100)', async () => {
    vi.useFakeTimers();
    await setup();

    // Initial load: locked regular user with 5 ACTIVE uploads, 2 in-flight, 1 technical_failed, 1 rejected
    // Wait: first test full unlock from 0 -> 1 via integrated modal flow
    httpTesting.expectOne('/api/me/uploads').flush({
      uploads: [],
      entitlement: {
        ...MOCK_ENTITLEMENT_DENIED_RESPONSE,
        qualifying_count: 0,
        min_required_tracks: 1,
        free_allowance_limit: 0,
        free_allowance_remaining: 0,
        contribution_level: EXPLORER_FIVE,
      },
      contribution_level: EXPLORER_FIVE,
    });
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(false);
    expect(fixture.nativeElement.querySelector('[data-testid="free-allowance-summary"]')).toBeNull();
    expect(
      fixture.nativeElement.querySelector('[data-testid="entitlement-status-pill"]').textContent,
    ).toContain('locked');

    // Open upload modal via Upload Track CTA
    (fixture.nativeElement.querySelector('[data-testid="upload-track-cta"]') as HTMLButtonElement).click();
    fixture.detectChanges();
    expect(component.uploadModalOpen()).toBe(true);

    // Validate GPX inside embedded UploadModalComponent
    const modal = fixture.debugElement.query(By.directive(UploadModalComponent))
      .componentInstance as UploadModalComponent;
    modal.selectFile(new File(['<gpx/>'], 'Carmel_Peak_2026.gpx'));
    fixture.detectChanges();
    expect(loadingOverlay.active()).toBe(false);

    httpTesting.expectOne('/api/uploads/validate').flush({
      ...MOCK_UPLOAD_VALIDATE_RESPONSE,
      upload_id: 'upload-e2e-1',
      filename: 'Carmel_Peak_2026.gpx',
    });
    fixture.detectChanges();

    // Select difficulty 2 & confirm
    (fixture.nativeElement.querySelector('[data-difficulty="2"]') as HTMLButtonElement).click();
    fixture.detectChanges();
    (fixture.nativeElement.querySelector('[data-testid="upload-confirm-btn"]') as HTMLButtonElement).click();
    fixture.detectChanges();
    expect(loadingOverlay.active()).toBe(false);

    const confirmReq = httpTesting.expectOne('/api/uploads/upload-e2e-1/confirm');
    const confirmResp: UploadConfirmResponse = {
      ...MOCK_UPLOAD_CONFIRM_RESPONSE,
      upload_id: 'upload-e2e-1',
      filename: 'Carmel_Peak_2026.gpx',
      status: 'PENDING',
      credit_state: 'PROVISIONAL',
      overall_difficulty: 2,
      entitlement: {
        ...MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
        allowed: true,
        qualifying_count: 8,
        min_required_tracks: 1,
        contribution_level: EXPLORER_FIVE,
      },
    };
    confirmReq.flush(confirmResp, { status: 202, statusText: 'Accepted' });
    fixture.detectChanges();

    // Modal closed, entitlement unlocked immediately, banner shows verbatim filename, polling active
    expect(component.uploadModalOpen()).toBe(false);
    expect(
      fixture.nativeElement.querySelector('[data-testid="entitlement-status-pill"]').textContent,
    ).toContain('unlocked');
    expect(fixture.nativeElement.querySelector('[data-testid="upload-accepted-banner"] bdi').textContent.trim()).toBe(
      'Carmel_Peak_2026.gpx',
    );
    expect(component.pollingActive()).toBe(true);

    // Immediate refresh returns PENDING (with 8 qualifying tracks, 5 active Explorer)
    const pendingItem: MyUploadItemSchema = {
      upload_id: 'upload-e2e-1',
      filename: 'Carmel_Peak_2026.gpx',
      status: 'PENDING',
      credit_state: 'PROVISIONAL',
      overall_difficulty: 2,
      submitted_at: '2026-12-05T12:00:00Z',
      processed_at: null,
      rejection_code: null,
      safe_error_message: null,
    };
    httpTesting.expectOne('/api/me/uploads').flush({
      uploads: [pendingItem],
      entitlement: confirmResp.entitlement,
      contribution_level: EXPLORER_FIVE,
    });
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('[data-testid="qualifying-progress"]').textContent).toContain('8');
    expect(fixture.nativeElement.querySelector('[data-testid="my-tracks-contribution-badge"]').textContent).toContain(
      '5 active tracks',
    );

    // Poll #1 -> transient 503 error must NOT kill polling
    vi.advanceTimersByTime(4500);
    httpTesting.expectOne('/api/me/uploads').flush({}, { status: 503, statusText: 'Down' });
    fixture.detectChanges();
    expect(component.pollingActive()).toBe(true);

    // Poll #2 -> RETRY status keeps polling active and shows retry label + processing notice
    vi.advanceTimersByTime(4500);
    httpTesting.expectOne('/api/me/uploads').flush({
      uploads: [{ ...pendingItem, status: 'RETRY' }],
      entitlement: confirmResp.entitlement,
      contribution_level: EXPLORER_FIVE,
    });
    fixture.detectChanges();
    expect(component.pollingActive()).toBe(true);
    expect(fixture.nativeElement.querySelector('[data-testid="upload-item-status"]').textContent).toContain(
      'Retrying processing',
    );
    expect(fixture.nativeElement.querySelector('[data-testid="upload-item-processing"]')).not.toBeNull();

    // Poll #3 -> settles to ACTIVE (PERMANENT credit, qualifying_count stays 8 not 9, Explorer -> Adventurer)
    vi.advanceTimersByTime(4500);
    httpTesting.expectOne('/api/me/uploads').flush({
      uploads: [
        {
          ...pendingItem,
          status: 'ACTIVE',
          credit_state: 'PERMANENT',
          processed_at: '2026-12-05T12:01:00Z',
        },
      ],
      entitlement: {
        ...confirmResp.entitlement,
        qualifying_count: 8,
        contribution_level: ADVENTURER_SIX,
      },
      contribution_level: ADVENTURER_SIX,
    });
    fixture.detectChanges();

    expect(component.pollingActive()).toBe(false);
    expect(loadingOverlay.active()).toBe(false);
    expect(authState.contributionLevel()).toEqual(ADVENTURER_SIX);
    expect(fixture.nativeElement.querySelector('[data-testid="qualifying-progress"]').textContent).toContain('8');
    expect(fixture.nativeElement.querySelector('[data-testid="my-tracks-contribution-badge"]').textContent).toContain(
      'Adventurer',
    );
    expect(fixture.nativeElement.querySelector('[data-testid="my-tracks-contribution-badge"]').textContent).toContain(
      '4 more to Trailblazer',
    );

    // Dismiss accepted banner cleanly
    (fixture.nativeElement.querySelector('.ot-my-tracks__dismiss') as HTMLButtonElement).click();
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('[data-testid="upload-accepted-banner"]')).toBeNull();

    // Zero additional polling requests after settlement
    vi.advanceTimersByTime(15000);
    httpTesting.expectNone('/api/me/uploads');
  });

  it('renders every AC-101 contribution level boundary (0, 5, 6, 9, 10, 19, 20, 35) in both en and he and hides next target at Trail Master (AC-101, AC-102)', async () => {
    const boundaries: readonly {
      readonly info: ContributionLevelInfo;
      readonly expectedEn: string;
      readonly expectedHe: string;
      readonly expectProgress: boolean;
    }[] = [
      {
        info: { level: 'Explorer', badge_key: 'explorer', active_count: 0, next_level: 'Adventurer', tracks_to_next: 6 },
        expectedEn: 'Explorer',
        expectedHe: 'חוקר שטח',
        expectProgress: true,
      },
      {
        info: { level: 'Explorer', badge_key: 'explorer', active_count: 5, next_level: 'Adventurer', tracks_to_next: 1 },
        expectedEn: 'Explorer',
        expectedHe: 'חוקר שטח',
        expectProgress: true,
      },
      {
        info: { level: 'Adventurer', badge_key: 'adventurer', active_count: 6, next_level: 'Trailblazer', tracks_to_next: 4 },
        expectedEn: 'Adventurer',
        expectedHe: 'הרפתקן',
        expectProgress: true,
      },
      {
        info: { level: 'Adventurer', badge_key: 'adventurer', active_count: 9, next_level: 'Trailblazer', tracks_to_next: 1 },
        expectedEn: 'Adventurer',
        expectedHe: 'הרפתקן',
        expectProgress: true,
      },
      {
        info: { level: 'Trailblazer', badge_key: 'trailblazer', active_count: 10, next_level: 'Trail Master', tracks_to_next: 10 },
        expectedEn: 'Trailblazer',
        expectedHe: 'פורץ דרך',
        expectProgress: true,
      },
      {
        info: { level: 'Trailblazer', badge_key: 'trailblazer', active_count: 19, next_level: 'Trail Master', tracks_to_next: 1 },
        expectedEn: 'Trailblazer',
        expectedHe: 'פורץ דרך',
        expectProgress: true,
      },
      {
        info: { level: 'Trail Master', badge_key: 'trail_master', active_count: 20, next_level: null, tracks_to_next: null },
        expectedEn: 'Trail Master',
        expectedHe: 'מאסטר שטח',
        expectProgress: false,
      },
      {
        info: { level: 'Trail Master', badge_key: 'trail_master', active_count: 35, next_level: null, tracks_to_next: null },
        expectedEn: 'Trail Master',
        expectedHe: 'מאסטר שטח',
        expectProgress: false,
      },
    ];

    await setup();

    for (let idx = 0; idx < boundaries.length; idx += 1) {
      const boundary = boundaries[idx];
      if (idx > 0) {
        component.refreshUploads();
      }
      httpTesting.expectOne('/api/me/uploads').flush({
        uploads: [],
        entitlement: {
          ...MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
          contribution_level: boundary.info,
        },
        contribution_level: boundary.info,
      });

      i18n.setLanguage('en', { syncServer: false, broadcast: false });
      fixture.detectChanges();
      const badgeEl = fixture.nativeElement.querySelector('[data-testid="my-tracks-contribution-badge"]');
      expect(badgeEl.textContent).toContain(boundary.expectedEn);
      expect(badgeEl.textContent).toContain(String(boundary.info.active_count));

      const progressEl = fixture.nativeElement.querySelector('.ot-contribution-badge__progress');
      if (boundary.expectProgress) {
        expect(progressEl).not.toBeNull();
        expect(progressEl.textContent).toContain(String(boundary.info.tracks_to_next));
        expect(fixture.nativeElement.querySelector('[data-testid="trail-master-note"]')).toBeNull();
      } else {
        expect(progressEl).toBeNull();
        expect(fixture.nativeElement.querySelector('[data-testid="trail-master-note"]')).not.toBeNull();
      }

      i18n.setLanguage('he', { syncServer: false, broadcast: false });
      fixture.detectChanges();
      expect(badgeEl.textContent).toContain(boundary.expectedHe);
    }
  });

  it('renders all rejection codes and safely falls back to UNKNOWN without leaking raw i18n keys on unrecognized codes (AC-73, AC-110)', async () => {
    await setup();

    const response: MyUploadsResponse = {
      uploads: [
        {
          upload_id: 'rej-1',
          filename: 'deg.gpx',
          status: 'REJECTED',
          credit_state: 'NONE',
          overall_difficulty: 1,
          submitted_at: '2026-12-05T10:00:00Z',
          rejection_code: 'DEGENERATE_GEOMETRY',
        },
        {
          upload_id: 'rej-2',
          filename: 'outside.gpx',
          status: 'REJECTED',
          credit_state: 'NONE',
          overall_difficulty: 2,
          submitted_at: '2026-12-05T10:01:00Z',
          rejection_code: 'OUTSIDE_SERVICE_AREA',
        },
        {
          upload_id: 'rej-3',
          filename: 'quality.gpx',
          status: 'REJECTED',
          credit_state: 'NONE',
          overall_difficulty: 3,
          submitted_at: '2026-12-05T10:02:00Z',
          rejection_code: 'QUALITY_RULE_FAILED',
        },
        {
          upload_id: 'rej-4',
          filename: 'null-code.gpx',
          status: 'REJECTED',
          credit_state: 'NONE',
          overall_difficulty: null,
          submitted_at: '2026-12-05T10:03:00Z',
          rejection_code: null,
        },
        {
          upload_id: 'rej-5',
          filename: 'future-code.gpx',
          status: 'REJECTED',
          credit_state: 'NONE',
          overall_difficulty: 2,
          submitted_at: '2026-12-05T10:04:00Z',
          rejection_code: 'FUTURE_UNKNOWN_REASON' as RejectionCode,
        },
      ],
      entitlement: {
        ...MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
        admin_exempt: true,
      },
      contribution_level: EXPLORER_ZERO,
    };

    httpTesting.expectOne('/api/me/uploads').flush(response);
    fixture.detectChanges();

    // Admin exempt pill rendered
    expect(
      fixture.nativeElement.querySelector('[data-testid="entitlement-status-pill"]').textContent,
    ).toContain('Admin access');

    // Every rejection notice renders localized text with zero raw i18n keys
    for (const lang of ['en', 'he'] as const) {
      i18n.setLanguage(lang, { syncServer: false, broadcast: false });
      fixture.detectChanges();

      const notices = Array.from(
        fixture.nativeElement.querySelectorAll('[data-testid="upload-item-rejection"]'),
      ).map((el) => (el as HTMLElement).textContent?.trim() ?? '');

      expect(notices).toHaveLength(5);
      for (const text of notices) {
        expect(text.length).toBeGreaterThan(5);
        expect(text).not.toContain('upload.rejections.');
        expect(text).not.toContain('FUTURE_UNKNOWN_REASON');
      }
      // Fallback item (rej-5) matches UNKNOWN fallback item (rej-4)
      expect(notices[4]).toBe(notices[3]);
    }
  });

  it('preserves open upload modal draft, selected difficulty, and submissions list across runtime RTL/LTR flips with zero reload or HTTP requests (AC-109, AC-110, AC-112)', async () => {
    await setup({}, 'he');

    httpTesting.expectOne('/api/me/uploads').flush({
      uploads: [
        {
          upload_id: 'u-rtl-1',
          filename: 'Golan_Trail_RTL_01.gpx',
          status: 'ACTIVE',
          credit_state: 'PERMANENT',
          overall_difficulty: 3,
          submitted_at: '2026-12-05T09:00:00Z',
          processed_at: '2026-12-05T09:01:00Z',
        },
      ],
      entitlement: MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
      contribution_level: EXPLORER_ZERO,
    });
    fixture.detectChanges();

    const pageSection = fixture.nativeElement.querySelector('[data-testid="my-tracks-page"]') as HTMLElement;
    expect(document.documentElement.getAttribute('dir')).toBe('rtl');
    expect(pageSection.getAttribute('dir')).toBe('rtl');

    // Open modal, validate draft, pick difficulty 3
    (fixture.nativeElement.querySelector('[data-testid="upload-track-cta"]') as HTMLButtonElement).click();
    fixture.detectChanges();
    const modal = fixture.debugElement.query(By.directive(UploadModalComponent))
      .componentInstance as UploadModalComponent;
    modal.selectFile(new File(['<gpx/>'], 'My_Carmel_Trail_01.gpx'));
    fixture.detectChanges();

    httpTesting.expectOne('/api/uploads/validate').flush({
      ...MOCK_UPLOAD_VALIDATE_RESPONSE,
      upload_id: 'draft-rtl-keep',
      filename: 'My_Carmel_Trail_01.gpx',
    });
    fixture.detectChanges();

    (fixture.nativeElement.querySelector('[data-difficulty="3"]') as HTMLButtonElement).click();
    fixture.detectChanges();

    // Switch he -> en -> he at runtime
    i18n.setLanguage('en', { syncServer: false, broadcast: false });
    fixture.detectChanges();
    expect(document.documentElement.getAttribute('dir')).toBe('ltr');
    expect(pageSection.getAttribute('dir')).toBe('ltr');
    expect(component.uploadModalOpen()).toBe(true);
    expect(modal.draft()?.upload_id).toBe('draft-rtl-keep');
    expect(modal.selectedDifficulty()).toBe(3);
    expect(
      fixture.nativeElement.querySelector('[data-testid="upload-draft-filename"]').textContent.trim(),
    ).toBe('My_Carmel_Trail_01.gpx');
    expect(
      fixture.nativeElement.querySelector('[data-testid="upload-item-filename"]').textContent.trim(),
    ).toBe('Golan_Trail_RTL_01.gpx');

    i18n.setLanguage('he', { syncServer: false, broadcast: false });
    fixture.detectChanges();
    expect(document.documentElement.getAttribute('dir')).toBe('rtl');
    expect(pageSection.getAttribute('dir')).toBe('rtl');
    expect(modal.draft()?.upload_id).toBe('draft-rtl-keep');
    expect(modal.selectedDifficulty()).toBe(3);

    // Zero extra HTTP requests fired during language switches
    httpTesting.expectNone(() => true);
  });

  it('exposes MY_TRACKS_ROUTES at path "" with MyTracksPageComponent and upload i18n provider, and persists updated min_required_tracks across remount (AC-68)', async () => {
    expect(MY_TRACKS_ROUTES).toHaveLength(1);
    expect(MY_TRACKS_ROUTES[0].path).toBe('');
    expect(MY_TRACKS_ROUTES[0].component).toBe(MyTracksPageComponent);
    expect(MY_TRACKS_ROUTES[0].providers?.length).toBeGreaterThan(0);

    await setup();
    httpTesting.expectOne('/api/me/uploads').flush({
      uploads: [
        {
          upload_id: 'u-persist-1',
          filename: 'Persisted_Track.gpx',
          status: 'ACTIVE',
          credit_state: 'PERMANENT',
          overall_difficulty: 2,
          submitted_at: '2026-12-05T08:00:00Z',
        },
      ],
      entitlement: {
        ...MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
        qualifying_count: 1,
        min_required_tracks: 1,
      },
      contribution_level: EXPLORER_ZERO,
    });
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('[data-testid="qualifying-progress"]').textContent).toContain(
      '1 of 1',
    );

    // Simulate logout + fresh login where admin raised min_required_tracks to 3
    fixture.destroy();
    authState.clearLocalSession();

    fixture = TestBed.createComponent(MyTracksPageComponent);
    component = fixture.componentInstance;
    fixture.detectChanges();

    httpTesting.expectOne('/api/me/uploads').flush({
      uploads: [
        {
          upload_id: 'u-persist-1',
          filename: 'Persisted_Track.gpx',
          status: 'ACTIVE',
          credit_state: 'PERMANENT',
          overall_difficulty: 2,
          submitted_at: '2026-12-05T08:00:00Z',
        },
      ],
      entitlement: {
        ...MOCK_ENTITLEMENT_DENIED_RESPONSE,
        allowed: false,
        qualifying_count: 1,
        min_required_tracks: 3,
      },
      contribution_level: EXPLORER_ZERO,
    });
    fixture.detectChanges();

    expect(fixture.nativeElement.querySelector('[data-testid="upload-item-filename"]').textContent.trim()).toBe(
      'Persisted_Track.gpx',
    );
    expect(fixture.nativeElement.querySelector('[data-testid="qualifying-progress"]').textContent).toContain(
      '1 of 3',
    );
  });
});
