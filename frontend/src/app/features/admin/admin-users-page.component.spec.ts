import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { LoadingOverlayService } from '../../core';
import { MOCK_ADMIN_USERS_RESPONSE } from '../../shared/contracts';
import { AdminUsersPageComponent } from './admin-users-page.component';

describe('AdminUsersPageComponent (AC-42, AC-49, AC-110)', () => {
  let httpMock: HttpTestingController;
  let loadingOverlay: LoadingOverlayService;

  beforeEach(() => {
    localStorage.clear();
    TestBed.configureTestingModule({
      imports: [AdminUsersPageComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    httpMock = TestBed.inject(HttpTestingController);
    loadingOverlay = TestBed.inject(LoadingOverlayService);
  });

  afterEach(() => {
    httpMock.verify();
    loadingOverlay.reset();
  });

  it('auto-loads users without global spinner, renders 6 columns with <bdi> verbatim names/usernames, and never exposes password or created_at (AC-42, AC-49)', () => {
    const fixture = TestBed.createComponent(AdminUsersPageComponent);
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(false);

    const req = httpMock.expectOne('/api/admin/users');
    expect(req.request.method).toBe('GET');
    req.flush(MOCK_ADMIN_USERS_RESPONSE);
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(false);
    const el = fixture.nativeElement as HTMLElement;
    const headers = el.querySelectorAll('thead th');
    expect(headers.length).toBe(6);

    const row1 = el.querySelector('[data-testid="user-row-1"]');
    const row101 = el.querySelector('[data-testid="user-row-101"]');
    expect(row1).not.toBeNull();
    expect(row101).not.toBeNull();

    const bdiValues = Array.from(row101?.querySelectorAll('bdi') ?? []).map((n) =>
      n.textContent?.trim(),
    );
    expect(bdiValues).toEqual(['101', 'EyalRider', 'Eyal', 'Cohen', 'eyal@example.com']);

    const fullText = el.textContent ?? '';
    expect(fullText).not.toMatch(/password_hash|created_at/i);
  });

  it('surfaces errors via ApiErrorService cleanly without global spinner', () => {
    const fixture = TestBed.createComponent(AdminUsersPageComponent);
    fixture.detectChanges();

    httpMock
      .expectOne('/api/admin/users')
      .flush({ code: 'FORBIDDEN', message: 'Forbidden' }, { status: 403, statusText: 'Forbidden' });
    fixture.detectChanges();

    expect(loadingOverlay.active()).toBe(false);
    expect(fixture.componentInstance.error()?.code).toBe('FORBIDDEN');
    expect(
      (fixture.nativeElement as HTMLElement).querySelector('[data-testid="users-load-error"]'),
    ).not.toBeNull();
  });
});
