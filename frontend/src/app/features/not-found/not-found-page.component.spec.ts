import { TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { I18nService } from '../../core/i18n';
import { NotFoundPageComponent } from './not-found-page.component';
import { NOT_FOUND_ROUTES } from './not-found.routes';

describe('NotFoundPageComponent (AC-51, AC-109..AC-110)', () => {
  let i18n: I18nService;

  beforeEach(() => {
    localStorage.clear();
    document.documentElement.removeAttribute('lang');
    document.documentElement.removeAttribute('dir');

    TestBed.configureTestingModule({
      imports: [NotFoundPageComponent],
      providers: [provideRouter([])],
    });
    i18n = TestBed.inject(I18nService);
  });

  afterEach(() => {
    localStorage.clear();
  });

  it('exports NOT_FOUND_ROUTES pointing to NotFoundPageComponent', () => {
    expect(NOT_FOUND_ROUTES).toHaveLength(1);
    expect(NOT_FOUND_ROUTES[0].component).toBe(NotFoundPageComponent);
  });

  it('AC-51 & AC-109: renders localized "Page not found!" and routerLink="/" across Hebrew RTL and English LTR', () => {
    const fixture = TestBed.createComponent(NotFoundPageComponent);
    fixture.detectChanges();

    const root = fixture.nativeElement as HTMLElement;
    const section = root.querySelector('[data-testid="not-found-page"]') as HTMLElement;
    const title = root.querySelector('[data-testid="not-found-title"]') as HTMLElement;
    const homeLink = root.querySelector('[data-testid="not-found-home-link"]') as HTMLAnchorElement;

    // Default Hebrew RTL
    expect(section.getAttribute('dir')).toBe('rtl');
    expect(title.textContent?.trim()).toBe('העמוד לא נמצא!');
    expect(homeLink.getAttribute('href')).toBe('/');

    // Switch to English LTR
    i18n.setLanguage('en');
    fixture.detectChanges();

    expect(section.getAttribute('dir')).toBe('ltr');
    expect(title.textContent?.trim()).toBe('Page not found!');
    expect(homeLink.getAttribute('href')).toBe('/');
  });
});
