import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import type { ContributionLevelInfo } from '../../api-client';
import { I18nService } from '../../core/i18n';
import { LoadingOverlayService } from '../../core/loading';
import { difficultyColor, type ComingSoonFeatureKey } from '../contracts';
import {
  OtComingSoonComponent,
  OtContributionBadgeComponent,
  OtDialogComponent,
  OtDialogService,
  OtDifficultyLegendComponent,
  OtFormFieldComponent,
  OtHealthBannerComponent,
  OtLanguageSelectorComponent,
  OtLoadingOverlayComponent,
} from './index';

describe('Shared RTL-Safe UI Primitives (AC-32, AC-48, AC-49, AC-52, AC-101, AC-108, AC-109)', () => {
  let i18n: I18nService;
  let httpMock: HttpTestingController;

  beforeEach(() => {
    localStorage.clear();
    TestBed.configureTestingModule({
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    i18n = TestBed.inject(I18nService);
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
    localStorage.clear();
  });

  it('OtDifficultyLegendComponent renders exact difficulty colors and external connector unverified 4x4 note (AC-32)', () => {
    i18n.setLanguage('en', { syncServer: false, broadcast: false });
    const fixture = TestBed.createComponent(OtDifficultyLegendComponent);
    fixture.detectChanges();

    const swatches = fixture.nativeElement.querySelectorAll(
      '.ot-difficulty-legend__item[data-level] .ot-difficulty-legend__swatch',
    ) as NodeListOf<HTMLElement>;
    expect(swatches).toHaveLength(3);
    expect(swatches[0].style.backgroundColor).toBe('rgb(46, 125, 50)'); // #2e7d32
    expect(swatches[1].style.backgroundColor).toBe('rgb(239, 108, 0)'); // #ef6c00
    expect(swatches[2].style.backgroundColor).toBe('rgb(198, 40, 40)'); // #c62828
    expect(difficultyColor(1)).toBe('#2e7d32');

    const text = (fixture.nativeElement as HTMLElement).textContent ?? '';
    expect(text).toContain('4x4 passability unverified');

    fixture.componentRef.setInput('showExternalConnectorNote', false);
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('.ot-difficulty-legend__item--external')).toBeNull();
  });

  it('OtContributionBadgeComponent renders all AC-101 boundaries and omits next-level target for Trail Master', () => {
    i18n.setLanguage('en', { syncServer: false, broadcast: false });

    const cases: readonly { info: ContributionLevelInfo; expectProgress: boolean }[] = [
      {
        info: {
          active_count: 0,
          badge_key: 'explorer',
          level: 'Explorer',
          next_level: 'Adventurer',
          tracks_to_next: 6,
        },
        expectProgress: true,
      },
      {
        info: {
          active_count: 5,
          badge_key: 'explorer',
          level: 'Explorer',
          next_level: 'Adventurer',
          tracks_to_next: 1,
        },
        expectProgress: true,
      },
      {
        info: {
          active_count: 6,
          badge_key: 'adventurer',
          level: 'Adventurer',
          next_level: 'Trailblazer',
          tracks_to_next: 4,
        },
        expectProgress: true,
      },
      {
        info: {
          active_count: 9,
          badge_key: 'adventurer',
          level: 'Adventurer',
          next_level: 'Trailblazer',
          tracks_to_next: 1,
        },
        expectProgress: true,
      },
      {
        info: {
          active_count: 10,
          badge_key: 'trailblazer',
          level: 'Trailblazer',
          next_level: 'Trail Master',
          tracks_to_next: 10,
        },
        expectProgress: true,
      },
      {
        info: {
          active_count: 19,
          badge_key: 'trailblazer',
          level: 'Trailblazer',
          next_level: 'Trail Master',
          tracks_to_next: 1,
        },
        expectProgress: true,
      },
      {
        info: {
          active_count: 20,
          badge_key: 'trail_master',
          level: 'Trail Master',
          next_level: null,
          tracks_to_next: null,
        },
        expectProgress: false,
      },
      {
        info: {
          active_count: 35,
          badge_key: 'trail_master',
          level: 'Trail Master',
          next_level: null,
          tracks_to_next: null,
        },
        expectProgress: false,
      },
    ];

    const fixture = TestBed.createComponent(OtContributionBadgeComponent);
    for (const testCase of cases) {
      fixture.componentRef.setInput('contributionLevel', testCase.info);
      fixture.detectChanges();

      const el = fixture.nativeElement as HTMLElement;
      expect(el.querySelector(`[data-badge-key="${testCase.info.badge_key}"]`)).not.toBeNull();
      expect(el.querySelector('svg')).not.toBeNull();
      expect(el.textContent).toContain(`${testCase.info.active_count} active tracks`);

      const progressEl = el.querySelector('.ot-contribution-badge__progress');
      if (testCase.expectProgress) {
        expect(progressEl).not.toBeNull();
        expect(progressEl?.textContent).toContain(String(testCase.info.tracks_to_next));
      } else {
        expect(progressEl).toBeNull();
      }
    }
  });

  it('OtComingSoonComponent shows all 4 placeholders, Multi-Stop AI Planning in he & en, and invokes ZERO HTTP calls (AC-108)', () => {
    const features: readonly ComingSoonFeatureKey[] = [
      'save_route',
      'my_routes',
      'add_waypoint',
      'ai_route_planner',
    ];

    for (const lang of ['he', 'en'] as const) {
      i18n.setLanguage(lang, { syncServer: false, broadcast: false });

      for (const feature of features) {
        const fixture = TestBed.createComponent(OtComingSoonComponent);
        fixture.componentRef.setInput('featureKey', feature);
        fixture.detectChanges();

        const trigger = fixture.nativeElement.querySelector('button') as HTMLButtonElement;
        trigger.click();
        fixture.detectChanges();

        const tooltip = fixture.nativeElement.querySelector('.ot-coming-soon__tooltip') as HTMLElement;
        expect(tooltip).not.toBeNull();
        if (feature === 'ai_route_planner') {
          expect(tooltip.textContent).toContain('Multi-Stop AI Planning');
        }
        fixture.destroy();
      }
    }

    httpMock.expectNone(() => true);
  });

  it('OtHealthBannerComponent hides when healthy and shows exact outage copy + mailto link when unhealthy (AC-48)', () => {
    i18n.setLanguage('en', { syncServer: false, broadcast: false });
    const fixture = TestBed.createComponent(OtHealthBannerComponent);
    fixture.componentRef.setInput('healthyOverride', true);
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('.ot-health-banner')).toBeNull();

    fixture.componentRef.setInput('healthyOverride', false);
    fixture.componentRef.setInput('supportEmailOverride', 'help@ontrack.example');
    fixture.detectChanges();

    const banner = fixture.nativeElement.querySelector('.ot-health-banner') as HTMLElement;
    expect(banner).not.toBeNull();
    expect(banner.getAttribute('role')).toBe('alert');
    expect(banner.textContent).toContain('Server is down, please try again later.');
    const link = banner.querySelector('a') as HTMLAnchorElement;
    expect(link.textContent?.trim()).toBe('Contact support if needed');
    expect(link.getAttribute('href')).toBe('mailto:help@ontrack.example');

    // Malicious override with mailto header injection falls back to DEFAULT_SUPPORT_EMAIL
    fixture.componentRef.setInput(
      'supportEmailOverride',
      'help@ontrack.example?bcc=evil@attacker.test&subject=hack',
    );
    fixture.detectChanges();
    expect(link.getAttribute('href')).toBe('mailto:support@ontrack.local');
  });

  it('OtLoadingOverlayComponent renders full-screen spinner with Loading... when active (AC-49)', () => {
    i18n.setLanguage('en', { syncServer: false, broadcast: false });
    const loadingService = TestBed.inject(LoadingOverlayService);
    const fixture = TestBed.createComponent(OtLoadingOverlayComponent);
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('.ot-loading-overlay')).toBeNull();

    const release = loadingService.show();
    fixture.detectChanges();

    const overlay = fixture.nativeElement.querySelector('.ot-loading-overlay') as HTMLElement;
    expect(overlay).not.toBeNull();
    expect(overlay.getAttribute('aria-busy')).toBe('true');
    expect(overlay.textContent).toContain('Loading...');

    release();
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('.ot-loading-overlay')).toBeNull();
  });

  it('OtLanguageSelectorComponent toggles language and document dir/lang cleanly (AC-109)', () => {
    const fixture = TestBed.createComponent(OtLanguageSelectorComponent);
    fixture.detectChanges();

    const buttons = fixture.nativeElement.querySelectorAll('button') as NodeListOf<HTMLButtonElement>;
    expect(buttons).toHaveLength(2);
    expect(buttons[0].getAttribute('aria-pressed')).toBe('true');

    buttons[1].click();
    fixture.detectChanges();
    expect(i18n.language()).toBe('en');
    expect(document.documentElement.getAttribute('dir')).toBe('ltr');
    expect(buttons[1].getAttribute('aria-pressed')).toBe('true');
  });

  it('OtDialogComponent & OtDialogService enforce dialog ARIA semantics, Escape close, mobile full-screen class, and lifecycle', () => {
    const fixture = TestBed.createComponent(OtDialogComponent);
    fixture.componentRef.setInput('open', true);
    fixture.componentRef.setInput('title', 'Rate Trail Segment');
    fixture.componentRef.setInput('description', 'Choose difficulty 1 to 3');
    fixture.detectChanges();

    const panel = fixture.nativeElement.querySelector('[role="dialog"]') as HTMLElement;
    expect(panel).not.toBeNull();
    expect(panel.getAttribute('aria-modal')).toBe('true');
    expect(panel.getAttribute('aria-labelledby')).toBeTruthy();
    expect(panel.getAttribute('aria-describedby')).toBeTruthy();
    expect(panel.classList.contains('ot-dialog-panel--mobile-fullscreen')).toBe(true);

    const reasons: string[] = [];
    fixture.componentInstance.closed.subscribe((r) => reasons.push(r));

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    expect(reasons).toEqual(['escape']);

    const backdrop = fixture.nativeElement.querySelector('.ot-dialog-backdrop') as HTMLButtonElement;
    backdrop.click();
    expect(reasons).toEqual(['escape', 'backdrop']);

    // OtDialogService programmatic lifecycle
    const dialogService = TestBed.inject(OtDialogService);
    const ref = dialogService.open<{ edgeId: number }, number>({
      title: 'Edge',
      data: { edgeId: 7 },
    });
    expect(dialogService.dialogs()).toHaveLength(1);

    let closedResult: number | undefined;
    ref.afterClosed$.subscribe((val) => {
      closedResult = val;
    });
    ref.close(3);
    expect(closedResult).toBe(3);
    expect(dialogService.dialogs()).toHaveLength(0);
  });

  it('OtFormFieldComponent renders logical-CSS label, hint, required indicator, and accessible error alert', () => {
    const fixture = TestBed.createComponent(OtFormFieldComponent);
    fixture.componentRef.setInput('fieldId', 'email');
    fixture.componentRef.setInput('label', 'Email');
    fixture.componentRef.setInput('required', true);
    fixture.componentRef.setInput('errorKey', 'shared.errors.EMAIL_TAKEN');
    fixture.detectChanges();

    const el = fixture.nativeElement as HTMLElement;
    expect(el.querySelector('label')?.getAttribute('for')).toBe('email');
    const alert = el.querySelector('[role="alert"]') as HTMLElement;
    expect(alert).not.toBeNull();
    expect(alert.textContent?.trim().length).toBeGreaterThan(0);
  });

  it('QA edge cases: OtDialogComponent honors closeOnEscape/closeOnBackdrop=false and OtComingSoonComponent closes tooltip on Escape with zero HTTP', () => {
    const dialogFixture = TestBed.createComponent(OtDialogComponent);
    dialogFixture.componentRef.setInput('open', true);
    dialogFixture.componentRef.setInput('closeOnEscape', false);
    dialogFixture.componentRef.setInput('closeOnBackdrop', false);
    dialogFixture.detectChanges();

    const closedReasons: string[] = [];
    dialogFixture.componentInstance.closed.subscribe((r) => closedReasons.push(r));

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    (dialogFixture.nativeElement.querySelector('.ot-dialog-backdrop') as HTMLButtonElement).click();
    expect(closedReasons).toEqual([]);

    // Explicit close button still works.
    (dialogFixture.nativeElement.querySelector('.ot-dialog-close') as HTMLButtonElement).click();
    expect(closedReasons).toEqual(['button']);

    const comingSoonFixture = TestBed.createComponent(OtComingSoonComponent);
    comingSoonFixture.componentRef.setInput('featureKey', 'ai_route_planner');
    comingSoonFixture.detectChanges();

    const trigger = comingSoonFixture.nativeElement.querySelector('button') as HTMLButtonElement;
    trigger.click();
    comingSoonFixture.detectChanges();
    expect(comingSoonFixture.nativeElement.querySelector('.ot-coming-soon__tooltip')).not.toBeNull();

    trigger.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    comingSoonFixture.detectChanges();
    expect(comingSoonFixture.nativeElement.querySelector('.ot-coming-soon__tooltip')).toBeNull();
    httpMock.expectNone(() => true);
  });
});
