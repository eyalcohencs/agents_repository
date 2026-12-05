import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { By } from '@angular/platform-browser';
import { ActivatedRoute, Router, convertToParamMap } from '@angular/router';
import { BehaviorSubject } from 'rxjs';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  ContributionLevelInfo,
  MyUploadsResponse,
  UploadConfirmResponse,
} from '../../api-client';
import { AuthStateService, I18nService } from '../../core';
import {
  MOCK_CONTRIBUTION_LEVEL_ADVENTURER,
  MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
  MOCK_ENTITLEMENT_DENIED_RESPONSE,
  MOCK_UPLOAD_CONFIRM_RESPONSE,
} from '../../shared/contracts';
import { OtComingSoonComponent } from '../../shared/ui';
import {
  MY_TRACKS_POLL_INTERVAL_MS,
  MyTracksPageComponent,
} from './my-tracks-page.component';

const EXPLORER_FIVE_ACTIVE: ContributionLevelInfo = {
  level: 'Explorer',
  badge_key: 'explorer',
  active_count: 5,
  next_level: 'Adventurer',
  tracks_to_next: 1,
};

const TRAIL_MASTER_LEVEL: ContributionLevelInfo = {
  level: 'Trail Master',
  badge_key: 'trail_master',
  active_count: 24,
  next_level: null,
  tracks_to_next: null,
};

function createEmptyResponse(): MyUploadsResponse {
  return {
    uploads: [],
    entitlement: {
      ...MOCK_ENTITLEMENT_DENIED_RESPONSE,
      free_allowance_limit: 2,
      free_allowance_remaining: 1,
    },
    contribution_level: MOCK_ENTITLEMENT_DENIED_RESPONSE.contribution_level,
  };
}

function createMixedStatesResponse(): MyUploadsResponse {
  return {
    uploads: [
      {
        upload_id: 'u-draft-ignored',
        filename: 'should-not-appear.gpx',
        status: 'DRAFT',
        credit_state: 'NONE',
        overall_difficulty: null,
        submitted_at: '2026-12-05T10:00:00Z',
        processed_at: null,
        rejection_code: null,
        safe_error_message: null,
      },
      {
        upload_id: 'u-active',
        filename: 'My_Carmel_Trail_01.gpx',
        status: 'ACTIVE',
        credit_state: 'PERMANENT',
        overall_difficulty: 2,
        submitted_at: '2026-12-05T10:15:00Z',
        processed_at: '2026-12-05T10:16:00Z',
        rejection_code: null,
        safe_error_message: null,
      },
      {
        upload_id: 'u-rejected',
        filename: 'outside-area.kml',
        status: 'REJECTED',
        credit_state: 'NONE',
        overall_difficulty: 1,
        submitted_at: '2026-12-05T10:20:00Z',
        processed_at: '2026-12-05T10:21:00Z',
        rejection_code: 'OUTSIDE_SERVICE_AREA',
        safe_error_message: null,
      },
      {
        upload_id: 'u-tech-failed',
        filename: 'delayed-track.twl',
        status: 'TECHNICAL_FAILED',
        credit_state: 'PROVISIONAL',
        overall_difficulty: 3,
        submitted_at: '2026-12-05T10:25:00Z',
        processed_at: null,
        rejection_code: null,
        safe_error_message: 'Traceback (most recent call last): psycopg.OperationalError',
      },
    ],
    entitlement: {
      ...MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
      qualifying_count: 8,
      min_required_tracks: 1,
      free_allowance_limit: 2,
      free_allowance_remaining: 2,
      grace_until: '2026-12-06T10:20:00Z',
      contribution_level: TRAIL_MASTER_LEVEL,
    },
    contribution_level: TRAIL_MASTER_LEVEL,
  };
}

describe('MyTracksPageComponent (T-023: AC-58, AC-61, AC-68, AC-73, AC-100–AC-102, AC-108–AC-110)', () => {
  let fixture: ComponentFixture<MyTracksPageComponent>;
  let component: MyTracksPageComponent;
  let httpTesting: HttpTestingController;
  let authState: AuthStateService;
  let i18n: I18nService;
  let queryParamSubject: BehaviorSubject<ReturnType<typeof convertToParamMap>>;
  let navigateSpy: ReturnType<typeof vi.fn>;

  async function setup(initialQueryParams: Record<string, string> = {}): Promise<void> {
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
    i18n.setLanguage('en', { syncServer: false, broadcast: false });
    httpTesting = TestBed.inject(HttpTestingController);
    authState = TestBed.inject(AuthStateService);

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

  it('renders empty state, entitlement/free-allowance summary, Upload CTA, and My Routes Coming Soon with zero extra HTTP calls (AC-73, AC-108)', async () => {
    await setup();

    const req = httpTesting.expectOne('/api/me/uploads');
    expect(req.request.method).toBe('GET');
    req.flush(createEmptyResponse());
    fixture.detectChanges();

    expect(fixture.nativeElement.querySelector('[data-testid="empty-tracks-state"]')).not.toBeNull();
    expect(fixture.nativeElement.querySelector('[data-testid="upload-track-cta"]')).not.toBeNull();
    expect(fixture.nativeElement.querySelector('[data-testid="empty-upload-cta"]')).not.toBeNull();
    expect(fixture.nativeElement.querySelector('[data-testid="qualifying-progress"]').textContent).toContain('0');
    expect(fixture.nativeElement.querySelector('[data-testid="free-allowance-summary"]').textContent).toContain('1');
    expect(authState.contributionLevel()?.badge_key).toBe('explorer');

    // Click My Routes Coming Soon placeholder -> tooltip opens, zero HTTP calls sent
    const comingSoon = fixture.debugElement.query(By.directive(OtComingSoonComponent));
    expect(comingSoon).not.toBeNull();
    const trigger = comingSoon.nativeElement.querySelector('button') as HTMLButtonElement;
    trigger.click();
    fixture.detectChanges();

    expect(comingSoon.nativeElement.querySelector('[role="status"]')).not.toBeNull();
    httpTesting.expectNone(() => true);
  });

  it('renders ACTIVE, REJECTED, and TECHNICAL_FAILED items, filters DRAFT, hides raw exceptions, preserves verbatim filenames, and hides next target at Trail Master (AC-73, AC-101, AC-110)', async () => {
    await setup();
    httpTesting.expectOne('/api/me/uploads').flush(createMixedStatesResponse());
    fixture.detectChanges();

    const items = fixture.nativeElement.querySelectorAll('.ot-my-tracks__item');
    expect(items.length).toBe(3); // DRAFT filtered out

    // Verbatim filename inside <bdi dir="ltr">
    const filenames = Array.from(
      fixture.nativeElement.querySelectorAll('[data-testid="upload-item-filename"]'),
    ).map((el) => (el as HTMLElement).textContent?.trim());
    expect(filenames).toEqual(['My_Carmel_Trail_01.gpx', 'outside-area.kml', 'delayed-track.twl']);

    const firstFilenameEl = fixture.nativeElement.querySelector('[data-testid="upload-item-filename"]');
    expect(firstFilenameEl.tagName.toLowerCase()).toBe('bdi');
    expect(firstFilenameEl.getAttribute('dir')).toBe('ltr');

    // Friendly rejection reason via rejectionCodeToI18nKey
    const rejectionEl = fixture.nativeElement.querySelector('[data-testid="upload-item-rejection"]');
    expect(rejectionEl.textContent).toContain('outside the supported service area');

    // Technical delay message NEVER exposes raw traceback
    const technicalEl = fixture.nativeElement.querySelector('[data-testid="upload-item-technical-delay"]');
    expect(technicalEl.textContent).toContain('temporarily delayed');
    expect(fixture.nativeElement.textContent).not.toContain('Traceback');
    expect(fixture.nativeElement.textContent).not.toContain('psycopg');

    // Trail Master badge hides next-level target and shows max level note
    expect(fixture.nativeElement.querySelector('.ot-contribution-badge__progress')).toBeNull();
    expect(fixture.nativeElement.querySelector('[data-testid="trail-master-note"]')).not.toBeNull();
    expect(authState.contributionLevel()?.badge_key).toBe('trail_master');

    // Grace period shown
    expect(fixture.nativeElement.querySelector('[data-testid="grace-period-summary"]')).not.toBeNull();

    // Polling is NOT active because all 3 visible uploads are settled
    expect(component.pollingActive()).toBe(false);
  });

  it('auto-opens upload modal when ?upload=1 is present and clears the query param cleanly', async () => {
    await setup({ upload: '1' });
    httpTesting.expectOne('/api/me/uploads').flush(createEmptyResponse());
    fixture.detectChanges();

    expect(component.uploadModalOpen()).toBe(true);
    expect(navigateSpy).toHaveBeenCalledWith(
      [],
      expect.objectContaining({
        queryParams: { upload: null },
        queryParamsHandling: 'merge',
        replaceUrl: true,
      }),
    );
  });

  it('polls while in-flight uploads exist, updates navbar contribution level when PENDING becomes ACTIVE, and stops automatically once settled (AC-61, AC-73, AC-100)', async () => {
    vi.useFakeTimers();
    await setup();

    const pendingResponse: MyUploadsResponse = {
      uploads: [
        {
          upload_id: 'u-pending-1',
          filename: 'carmel-ridge.gpx',
          status: 'PENDING',
          credit_state: 'PROVISIONAL',
          overall_difficulty: 2,
          submitted_at: '2026-12-05T11:00:00Z',
          processed_at: null,
          rejection_code: null,
          safe_error_message: null,
        },
      ],
      entitlement: {
        ...MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
        qualifying_count: 6,
        contribution_level: EXPLORER_FIVE_ACTIVE,
      },
      contribution_level: EXPLORER_FIVE_ACTIVE,
    };

    httpTesting.expectOne('/api/me/uploads').flush(pendingResponse);
    fixture.detectChanges();

    expect(component.pollingActive()).toBe(true);
    expect(authState.contributionLevel()?.badge_key).toBe('explorer');
    expect(fixture.nativeElement.querySelector('[data-testid="polling-indicator"]')).not.toBeNull();

    // Advance 4500ms -> poll #1 returns PROCESSING (still in-flight)
    vi.advanceTimersByTime(4500);
    const poll1 = httpTesting.expectOne('/api/me/uploads');
    poll1.flush({
      ...pendingResponse,
      uploads: [{ ...pendingResponse.uploads[0], status: 'PROCESSING' }],
    });
    fixture.detectChanges();
    expect(component.pollingActive()).toBe(true);

    // Advance 4500ms -> poll #2 settles to ACTIVE and promotes Explorer -> Adventurer
    vi.advanceTimersByTime(4500);
    const poll2 = httpTesting.expectOne('/api/me/uploads');
    poll2.flush({
      uploads: [
        {
          ...pendingResponse.uploads[0],
          status: 'ACTIVE',
          credit_state: 'PERMANENT',
          processed_at: '2026-12-05T11:01:00Z',
        },
      ],
      entitlement: {
        ...MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
        qualifying_count: 6,
        contribution_level: MOCK_CONTRIBUTION_LEVEL_ADVENTURER,
      },
      contribution_level: MOCK_CONTRIBUTION_LEVEL_ADVENTURER,
    });
    fixture.detectChanges();

    // Polling stops immediately and navbar contribution level updates without reload
    expect(component.pollingActive()).toBe(false);
    expect(authState.contributionLevel()?.badge_key).toBe('adventurer');
    expect(authState.contributionLevel()?.active_count).toBe(6);
    expect(fixture.nativeElement.querySelector('[data-testid="polling-indicator"]')).toBeNull();

    // Advancing timers further sends ZERO extra HTTP requests
    vi.advanceTimersByTime(15000);
    httpTesting.expectNone('/api/me/uploads');
  });

  it('immediately applies entitlement from modal confirm response, triggers refresh, and starts polling (AC-58)', async () => {
    vi.useFakeTimers();
    await setup();
    httpTesting.expectOne('/api/me/uploads').flush(createEmptyResponse());
    fixture.detectChanges();

    expect(component.entitlement()?.allowed).toBe(false);
    expect(component.pollingActive()).toBe(false);

    const confirmResponse: UploadConfirmResponse = {
      ...MOCK_UPLOAD_CONFIRM_RESPONSE,
      filename: 'Fresh_Trail_2026.gpx',
      status: 'PENDING',
      credit_state: 'PROVISIONAL',
      entitlement: {
        ...MOCK_ENTITLEMENT_ALLOWED_RESPONSE,
        allowed: true,
        qualifying_count: 1,
        min_required_tracks: 1,
      },
    };

    component.onUploadConfirmed(confirmResponse);
    fixture.detectChanges();

    // Entitlement & banner update IMMEDIATELY before refresh finishes
    expect(component.entitlement()?.allowed).toBe(true);
    expect(component.entitlement()?.qualifying_count).toBe(1);
    expect(authState.contributionLevel()?.badge_key).toBe('adventurer');
    expect(component.pollingActive()).toBe(true);
    expect(fixture.nativeElement.querySelector('[data-testid="upload-accepted-banner"]').textContent).toContain(
      'Fresh_Trail_2026.gpx',
    );

    // Immediate refresh request fires
    const refreshReq = httpTesting.expectOne('/api/me/uploads');
    refreshReq.flush({
      uploads: [
        {
          upload_id: confirmResponse.upload_id,
          filename: confirmResponse.filename,
          status: 'PENDING',
          credit_state: 'PROVISIONAL',
          overall_difficulty: 2,
          submitted_at: confirmResponse.accepted_at,
          processed_at: null,
          rejection_code: null,
          safe_error_message: null,
        },
      ],
      entitlement: confirmResponse.entitlement,
      contribution_level: confirmResponse.entitlement.contribution_level,
    });
    fixture.detectChanges();

    expect(component.uploads().length).toBe(1);
    expect(component.pollingActive()).toBe(true);

    // Destroy cleans up polling timer cleanly
    fixture.destroy();
    vi.advanceTimersByTime(10000);
    httpTesting.expectNone('/api/me/uploads');
  });

  it('keeps Upload CTA accessible when loading uploads fails and allows retry', async () => {
    await setup();
    httpTesting
      .expectOne('/api/me/uploads')
      .flush({ code: 'SERVICE_UNAVAILABLE', message: 'Down' }, { status: 503, statusText: 'Down' });
    fixture.detectChanges();

    expect(fixture.nativeElement.querySelector('[data-testid="my-tracks-load-error"]')).not.toBeNull();
    expect(fixture.nativeElement.querySelector('[data-testid="upload-track-cta"]')).not.toBeNull();

    const retryBtn = fixture.nativeElement.querySelector(
      '[data-testid="retry-load-tracks-btn"]',
    ) as HTMLButtonElement;
    retryBtn.click();
    fixture.detectChanges();

    httpTesting.expectOne('/api/me/uploads').flush(createEmptyResponse());
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('[data-testid="my-tracks-load-error"]')).toBeNull();
  });
});
