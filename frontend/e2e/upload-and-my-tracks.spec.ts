import { expect, test } from '@playwright/test';
import { installMockApi } from './helpers/mock-api';
import {
  assertNoHorizontalOverflow,
  assertNoRawI18nKeys,
  switchLanguage,
} from './helpers/ui-helpers';

const VALID_MULTI_SEGMENT_GPX = `<?xml version="1.0" encoding="UTF-8"?>
<!-- MULTI_SEG -->
<gpx version="1.1" creator="OnTrackE2E">
  <trk>
    <trkseg><trkpt lat="32.59" lon="34.99"/><trkpt lat="32.60" lon="35.00"/></trkseg>
    <trkseg><trkpt lat="32.605" lon="35.005"/><trkpt lat="32.612" lon="35.012"/></trkseg>
  </trk>
</gpx>`;

test.describe('Upload modal & My Tracks lifecycle (AC-53..AC-73, AC-100, AC-102)', () => {
  test('validates file errors, draft cancel, multi-segment preview, mandatory difficulty, 202 provisional unlock, and polls PENDING -> ACTIVE', async ({
    page,
  }) => {
    await page.clock.install();
    const api = await installMockApi(page, {
      initialUser: 'riderlocked',
      adminConfig: { min_required_tracks: 1, free_route_creations: 0 },
    });

    await page.goto('/my-tracks');
    await switchLanguage(page, 'en');

    await expect(page.getByTestId('entitlement-status-pill')).toContainText(/locked/i);
    await expect(page.getByTestId('empty-tracks-state')).toBeVisible();

    // Open Upload Modal
    await page.getByTestId('upload-track-cta').click();
    await expect(page.getByTestId('upload-step-select')).toBeVisible();

    // 1. Invalid file extension -> rejected with localized error (AC-53)
    await page.getByTestId('upload-file-input').setInputFiles({
      name: 'notes.txt',
      mimeType: 'text/plain',
      buffer: Buffer.from('not a track'),
    });
    await expect(page.getByTestId('upload-validation-error')).toBeVisible();
    await expect(page.getByTestId('upload-validation-error')).toHaveAttribute(
      'data-error-code',
      'UNSUPPORTED_FORMAT',
    );

    // 2. Upload valid GPX then cancel -> fires DELETE /api/uploads/:id (draft cancel)
    await page.getByTestId('upload-file-input').setInputFiles({
      name: 'draft_cancel_me.gpx',
      mimeType: 'application/gpx+xml',
      buffer: Buffer.from(VALID_MULTI_SEGMENT_GPX),
    });
    await expect(page.getByTestId('upload-step-preview')).toBeVisible();
    await page.getByTestId('upload-cancel-btn').click();
    await expect(page.getByTestId('upload-modal-body')).toHaveCount(0);
    await expect
      .poll(() => api.getRequestsFor(/^\/api\/uploads\/upl-\d+$/, 'DELETE').length)
      .toBe(1);

    // 3. Re-open, upload multi-segment GPX with verbatim UGC filename (AC-55, AC-56, AC-100, AC-102)
    const ugcFilename = 'Nahal_Zin_multi_שטח_2026.gpx';
    await page.getByTestId('upload-track-cta').click();
    await page.getByTestId('upload-file-input').setInputFiles({
      name: ugcFilename,
      mimeType: 'application/gpx+xml',
      buffer: Buffer.from(VALID_MULTI_SEGMENT_GPX),
    });

    await expect(page.getByTestId('upload-step-preview')).toBeVisible();
    await expect(page.getByTestId('upload-draft-filename')).toHaveText(ugcFilename);
    await expect(page.getByTestId('upload-multi-segment-notice')).toBeVisible();
    await expect(page.getByTestId('upload-preview-map')).toBeVisible();
    await expect(page.getByTestId('upload-unrated-hint')).toBeVisible();

    // Confirm disabled until difficulty 1-3 is selected (AC-57)
    const confirmBtn = page.getByTestId('upload-confirm-btn');
    await expect(confirmBtn).toBeDisabled();

    await page.locator('ot-upload-modal [data-difficulty="2"]').click();
    await expect(page.getByTestId('upload-unrated-hint')).toHaveCount(0);
    await expect(confirmBtn).toBeEnabled();

    // Script worker transition: on next poll after confirm, PENDING -> ACTIVE (AC-66)
    let pollsAfterConfirm = 0;
    api.onGetMyUploads = (_count, uploads) => {
      if (uploads.length > 0 && uploads[0].status === 'PENDING') {
        pollsAfterConfirm += 1;
        if (pollsAfterConfirm >= 2) {
          uploads[0].status = 'ACTIVE';
          uploads[0].credit_state = 'PERMANENT';
          uploads[0].processed_at = new Date().toISOString();
        }
      }
    };

    // Confirm -> 202 immediate provisional unlock (AC-58, AC-61)
    await confirmBtn.click();
    await expect(page.getByTestId('upload-modal-body')).toHaveCount(0);
    await expect(page.getByTestId('upload-accepted-banner')).toContainText(ugcFilename);
    await expect(page.getByTestId('entitlement-status-pill')).toContainText(/eligible|unlocked/i);
    await expect(page.getByTestId('polling-indicator')).toBeVisible();

    // Verbatim UGC filename preserved in both EN and HE (AC-100, AC-102)
    await expect(page.getByTestId('upload-item-filename').first()).toHaveText(ugcFilename);
    await expect(page.getByTestId('upload-item-credit').first()).toHaveAttribute(
      'data-credit-state',
      'PROVISIONAL',
    );
    // Contribution badge remains Explorer (0 active tracks while PENDING — ACTIVE-only per AC-71)
    await expect(page.getByTestId('my-tracks-contribution-badge')).toContainText('0');

    // Advance polling timer (4.5s) -> transitions PENDING -> ACTIVE, stops polling, increments active count
    await page.clock.runFor(5_000);
    await expect(page.getByTestId('polling-indicator')).toHaveCount(0);
    await expect(page.locator('[data-testid="uploads-list"] li').first()).toHaveAttribute(
      'data-status',
      'ACTIVE',
    );
    await expect(page.getByTestId('upload-item-credit').first()).toHaveAttribute(
      'data-credit-state',
      'PERMANENT',
    );
    await expect(page.getByTestId('my-tracks-contribution-badge')).toContainText('1');

    // Switch to Hebrew -> UGC filename stays verbatim while UI chrome translates
    await switchLanguage(page, 'he');
    await expect(page.getByTestId('upload-item-filename').first()).toHaveText(ugcFilename);
    await assertNoRawI18nKeys(page);
    await assertNoHorizontalOverflow(page);
  });

  test('displays rejection grace period persisted across session reload and Trail Master badge with no next-level target (AC-67, AC-68, AC-69, AC-71, AC-73)', async ({
    page,
  }) => {
    const graceUntil = new Date(Date.now() + 12 * 3600 * 1000).toISOString();
    const api = await installMockApi(page, {
      initialUser: 'riderlocked',
      adminConfig: { min_required_tracks: 2, free_route_creations: 0 },
      uploads: {
        riderlocked: [
          {
            upload_id: 'upl-rej-1',
            filename: 'bad_geometry_track.kml',
            status: 'REJECTED',
            credit_state: 'NONE',
            overall_difficulty: 3,
            submitted_at: '2026-01-10T09:00:00Z',
            processed_at: '2026-01-10T09:01:00Z',
            rejection_code: 'DEGENERATE_GEOMETRY',
            safe_error_message: 'Degenerate geometry',
            latest_ingestion_run: null,
          },
        ],
      },
    });
    const lockedUser = api.users.find((u) => u.username === 'riderlocked')!;
    lockedUser.grace_until = graceUntil;

    await page.goto('/my-tracks');
    await switchLanguage(page, 'en');

    await expect(page.getByTestId('grace-period-summary')).toBeVisible();
    await expect(page.getByTestId('upload-item-rejection')).toBeVisible();
    await expect(page.getByTestId('entitlement-status-pill')).toContainText(/eligible|unlocked/i);

    // Grace period persists across reload (AC-69)
    await page.reload();
    await expect(page.getByTestId('grace-period-summary')).toBeVisible();

    // Trail Master user (22 active tracks) displays Trail Master badge with NO next-level target (AC-73)
    await page.getByTestId('navbar-logout-btn').click();
    await expect(page).toHaveURL(/\/login$/);
    await page.getByTestId('login-username').fill('ridermaster');
    await page.getByTestId('login-password').fill('Password123!');
    await page.getByTestId('login-submit-btn').click();
    await expect(page).toHaveURL(/\/track-map$/);

    await page.getByTestId('navbar-my-tracks').click();
    await expect(page).toHaveURL(/\/my-tracks$/);

    const badge = page.getByTestId('my-tracks-contribution-badge');
    await expect(badge.locator('.ot-contribution-badge')).toHaveAttribute(
      'data-badge-key',
      'trail_master',
    );
    await expect(badge.locator('.ot-contribution-badge__progress')).toHaveCount(0);
    await expect(page.getByTestId('trail-master-note')).toBeVisible();
    await assertNoRawI18nKeys(page);
    await assertNoHorizontalOverflow(page);
  });
});
