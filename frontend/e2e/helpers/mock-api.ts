import type { BrowserContext, Page, Route } from '@playwright/test';
import type {
  AdminConfigResponse,
  AdminConfigUpdateRequest,
  AdminNetworkEdgesGeoJsonResponse,
  AdminNetworkNodesGeoJsonResponse,
  AdminUserSchema,
  AuthMeResponse,
  BatchImportSource,
  BatchImportStatusResponse,
  ContributionLevelInfo,
  DifficultyLevel,
  EdgeRatingResponse,
  EntitlementResponse,
  HealthResponse,
  LocationSearchResponse,
  LocationSearchResultSchema,
  LoginResponse,
  MyUploadItemSchema,
  NetworkEdgeSchema,
  PublicConfigResponse,
  RegisterRequest,
  RouteCreateRequest,
  RouteCreateResponse,
  RouteSegmentSchema,
  UploadConfirmResponse,
  UploadPreviewSegmentSchema,
  UploadValidateResponse,
  UserRole,
} from '../../src/app/api-client/models';

const TRANSPARENT_PNG_1X1 = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==',
  'base64',
);

export interface MockUserRecord {
  id: number;
  username: string;
  password: string;
  email: string;
  first_name: string;
  last_name: string;
  user_type: UserRole;
  preferred_language: 'he' | 'en';
  free_allowance_used: number;
  grace_until: string | null;
  active_tracks_override?: number;
}

export interface RecordedApiRequest {
  method: string;
  path: string;
  searchParams: Record<string, string>;
  headers: Record<string, string>;
  body: unknown;
}

export interface MockRouteBehavior {
  status?: number;
  code?: string;
  message?: string;
  retryAfterSeconds?: number;
  abort?: boolean;
  delayMs?: number;
  /** When true, marks the request_id as completed on the server before aborting so a retry replays. */
  commitBeforeAbort?: boolean;
  segments?: RouteSegmentSchema[];
}

export interface MockSearchBehavior {
  status?: number;
  code?: string;
  retryAfterSeconds?: number;
  delayMs?: number;
  results?: LocationSearchResultSchema[];
}

export interface MockApiOptions {
  initialUser?: string | null;
  healthy?: boolean;
  publicConfig?: Partial<PublicConfigResponse>;
  adminConfig?: Partial<AdminConfigResponse>;
  users?: MockUserRecord[];
  uploads?: Record<string, MyUploadItemSchema[]>;
  networkEdges?: NetworkEdgeSchema[];
  networkEdgesTruncated?: boolean;
}

export function computeContributionLevel(activeCount: number): ContributionLevelInfo {
  if (activeCount >= 20) {
    return {
      active_count: activeCount,
      badge_key: 'trail_master',
      level: 'Trail Master',
      next_level: null,
      tracks_to_next: null,
    };
  }
  if (activeCount >= 10) {
    return {
      active_count: activeCount,
      badge_key: 'trailblazer',
      level: 'Trailblazer',
      next_level: 'Trail Master',
      tracks_to_next: 20 - activeCount,
    };
  }
  if (activeCount >= 3) {
    return {
      active_count: activeCount,
      badge_key: 'adventurer',
      level: 'Adventurer',
      next_level: 'Trailblazer',
      tracks_to_next: 10 - activeCount,
    };
  }
  return {
    active_count: activeCount,
    badge_key: 'explorer',
    level: 'Explorer',
    next_level: 'Adventurer',
    tracks_to_next: 3 - activeCount,
  };
}

export function defaultUsers(): MockUserRecord[] {
  return [
    {
      id: 1,
      username: 'riderregular',
      password: 'Password123!',
      email: 'rider@ontrack.local',
      first_name: 'Dana',
      last_name: 'Levi',
      user_type: 'regular',
      preferred_language: 'he',
      free_allowance_used: 0,
      grace_until: null,
    },
    {
      id: 2,
      username: 'riderlocked',
      password: 'Password123!',
      email: 'locked@ontrack.local',
      first_name: 'Noam',
      last_name: 'Cohen',
      user_type: 'regular',
      preferred_language: 'he',
      free_allowance_used: 2,
      grace_until: null,
    },
    {
      id: 3,
      username: 'ridermaster',
      password: 'Password123!',
      email: 'master@ontrack.local',
      first_name: 'Yael',
      last_name: 'Mizrahi',
      user_type: 'regular',
      preferred_language: 'en',
      free_allowance_used: 0,
      grace_until: null,
      active_tracks_override: 22,
    },
    {
      id: 4,
      username: 'adminsys',
      password: 'Password123!',
      email: 'admin@ontrack.local',
      first_name: 'Eyal',
      last_name: 'Admin',
      user_type: 'system',
      preferred_language: 'he',
      free_allowance_used: 0,
      grace_until: null,
      active_tracks_override: 5,
    },
    {
      id: 5,
      username: 'riderinactive',
      password: 'Password123!',
      email: 'inactive@ontrack.local',
      first_name: 'Omer',
      last_name: 'Disabled',
      user_type: 'inactive',
      preferred_language: 'he',
      free_allowance_used: 0,
      grace_until: null,
    },
  ];
}

export function defaultNetworkEdges(): NetworkEdgeSchema[] {
  // Edge 101 passes directly through default center (32.6, 35.0)
  // Edge 102 is offset south so single-edge clicking at center hits 101 cleanly when alone,
  // or can be placed close for disambiguation tests.
  return [
    {
      edge_id: 101,
      avg_difficulty: 1.2,
      display_level: 1,
      report_count: 3,
      length_m: 1450,
      points: [
        { lat: 32.6, lng: 34.992 },
        { lat: 32.6, lng: 35.0 },
        { lat: 32.6, lng: 35.008 },
      ],
    },
    {
      edge_id: 102,
      avg_difficulty: 2.1,
      display_level: 2,
      report_count: 5,
      length_m: 980,
      points: [
        { lat: 32.585, lng: 34.992 },
        { lat: 32.585, lng: 35.008 },
      ],
    },
  ];
}

export function defaultRouteSegments(
  startLat: number,
  startLng: number,
  endLat: number,
  endLng: number,
): RouteSegmentSchema[] {
  const mid1Lat = startLat + (endLat - startLat) * 0.25;
  const mid1Lng = startLng + (endLng - startLng) * 0.25;
  const mid2Lat = startLat + (endLat - startLat) * 0.75;
  const mid2Lng = startLng + (endLng - startLng) * 0.75;

  return [
    {
      source: 'external',
      provider_profile: 'driving-car',
      points: [
        { lat: startLat, lng: startLng, ele: 120.5 },
        { lat: mid1Lat, lng: mid1Lng, ele: null },
      ],
    },
    {
      source: 'network',
      edge_id: 101,
      avg_difficulty: 2.0,
      display_level: 2,
      points: [
        { lat: mid1Lat, lng: mid1Lng, ele: 215.2 },
        { lat: mid2Lat, lng: mid2Lng, ele: 340.8 },
      ],
    },
    {
      source: 'external',
      provider_profile: 'driving-car',
      points: [
        { lat: mid2Lat, lng: mid2Lng, ele: 340.8 },
        { lat: endLat, lng: endLng, ele: undefined },
      ],
    },
  ];
}

function parseJsonBody(route: Route): unknown {
  const raw = route.request().postData();
  if (!raw) {
    return null;
  }
  try {
    return JSON.parse(raw);
  } catch {
    return raw;
  }
}

function extractFilenameFromMultipart(raw: string | null): string {
  if (!raw) {
    return 'track.gpx';
  }
  const match = /filename="([^"]+)"/i.exec(raw);
  return match?.[1] ?? 'track.gpx';
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export class MockApiController {
  healthy: boolean;
  publicConfig: PublicConfigResponse;
  adminConfig: AdminConfigResponse;
  users: MockUserRecord[];
  activeUsername: string | null;
  activeSessionId: string | null;
  uploadsByUser: Map<string, MyUploadItemSchema[]>;
  drafts: Map<string, UploadValidateResponse>;
  networkEdges: NetworkEdgeSchema[];
  networkEdgesTruncated: boolean;
  graphRevision = 4;
  userEdgeRatings = new Map<string, DifficultyLevel>();
  edgeRatingSaveError: { status: number; code: string; retryAfterSeconds?: number } | null = null;

  logoutFailMode: 'none' | '503' | 'abort' = 'none';
  adminMapDelayMs = 0;
  adminSingleNode = false;
  allow304 = true;
  adminConfigSaveError: { status: number; code: string } | null = null;
  batchImportConflict = false;
  batchCounter = 1;
  uploadCounter = 1;

  nextRouteBehaviors: MockRouteBehavior[] = [];
  searchHandler: ((query: string, lang: string | null) => MockSearchBehavior | null) | null = null;
  onGetMyUploads: ((pollCount: number, uploads: MyUploadItemSchema[]) => void) | null = null;
  myUploadsPollCount = 0;

  readonly completedRouteRequests = new Map<string, RouteCreateResponse>();
  readonly requests: RecordedApiRequest[] = [];
  tileRequestCount = 0;

  constructor(options: MockApiOptions = {}) {
    this.healthy = options.healthy ?? true;
    this.publicConfig = {
      max_upload_mb: options.publicConfig?.max_upload_mb ?? 10,
      network_layer_min_zoom: options.publicConfig?.network_layer_min_zoom ?? 12,
      support_email: options.publicConfig?.support_email ?? 'support@ontrack.test',
    };
    this.adminConfig = {
      min_required_tracks: options.adminConfig?.min_required_tracks ?? 2,
      point_simplification_distance_m: options.adminConfig?.point_simplification_distance_m ?? 15,
      node_snap_radius_m: options.adminConfig?.node_snap_radius_m ?? 25,
      free_route_creations: options.adminConfig?.free_route_creations ?? 2,
      rejected_track_grace_period_hours:
        options.adminConfig?.rejected_track_grace_period_hours ?? 24,
      updated_at: options.adminConfig?.updated_at ?? '2026-01-15T10:00:00Z',
      updated_by: options.adminConfig?.updated_by ?? 4,
    };
    this.users = options.users ? options.users.map((u) => ({ ...u })) : defaultUsers();
    this.activeUsername = options.initialUser ?? null;
    this.activeSessionId = this.activeUsername ? `sess-${this.activeUsername}-1` : null;
    this.uploadsByUser = new Map<string, MyUploadItemSchema[]>();
    if (options.uploads) {
      for (const [uname, list] of Object.entries(options.uploads)) {
        this.uploadsByUser.set(
          uname,
          list.map((item) => ({ ...item })),
        );
      }
    }
    this.drafts = new Map();
    this.networkEdges = options.networkEdges
      ? options.networkEdges.map((e) => ({ ...e, points: [...e.points] }))
      : defaultNetworkEdges();
    this.networkEdgesTruncated = options.networkEdgesTruncated ?? false;
  }

  getActiveUser(): MockUserRecord | null {
    if (!this.activeUsername) {
      return null;
    }
    return this.users.find((u) => u.username === this.activeUsername) ?? null;
  }

  getRequestsFor(pathPattern: string | RegExp, method?: string): RecordedApiRequest[] {
    return this.requests.filter((req) => {
      const pathOk =
        typeof pathPattern === 'string'
          ? req.path === pathPattern
          : pathPattern.test(req.path);
      const methodOk = !method || req.method.toUpperCase() === method.toUpperCase();
      return pathOk && methodOk;
    });
  }

  clearRecordedRequests(): void {
    this.requests.length = 0;
  }

  computeEntitlement(user: MockUserRecord): EntitlementResponse {
    const uploads = this.uploadsByUser.get(user.username) ?? [];
    const activeUploadsCount = uploads.filter((u) => u.status === 'ACTIVE').length;
    const activeCount =
      user.active_tracks_override !== undefined
        ? user.active_tracks_override + activeUploadsCount
        : activeUploadsCount;
    const provisionalCount = uploads.filter(
      (u) =>
        u.credit_state === 'PROVISIONAL' &&
        (u.status === 'PENDING' || u.status === 'PROCESSING' || u.status === 'RETRY'),
    ).length;
    const qualifyingCount = activeCount + provisionalCount;
    const contributionLevel = computeContributionLevel(activeCount);
    const adminExempt = user.user_type === 'system';
    const contributionEligible = qualifyingCount >= this.adminConfig.min_required_tracks;
    const freeLimit = this.adminConfig.free_route_creations;
    const freeRemaining = Math.max(0, freeLimit - user.free_allowance_used);
    const graceActive = user.grace_until !== null && new Date(user.grace_until).getTime() > Date.now();

    const allowed = adminExempt || contributionEligible || graceActive || freeRemaining > 0;
    let reason: EntitlementResponse['reason'] = null;
    if (!allowed) {
      reason = freeLimit > 0 ? 'ALLOWANCE_EXHAUSTED' : 'BELOW_THRESHOLD';
    }

    return {
      admin_exempt: adminExempt,
      allowed,
      contribution_eligible: contributionEligible,
      contribution_level: contributionLevel,
      free_allowance_limit: freeLimit,
      free_allowance_remaining: freeRemaining,
      grace_until: graceActive ? user.grace_until : null,
      min_required_tracks: this.adminConfig.min_required_tracks,
      qualifying_count: qualifyingCount,
      reason,
    };
  }

  async handleApiRoute(route: Route): Promise<void> {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname;
    const method = req.method().toUpperCase();
    const searchParams: Record<string, string> = {};
    url.searchParams.forEach((value, key) => {
      searchParams[key] = value;
    });
    const headers = req.headers();
    const body = method === 'GET' || method === 'HEAD' ? null : parseJsonBody(route);

    this.requests.push({ method, path, searchParams, headers, body });

    // 1. GET /api/health
    if (method === 'GET' && path === '/api/health') {
      if (!this.healthy) {
        await this.json(route, 503, {
          code: 'SERVICE_UNAVAILABLE',
          message: 'Database unavailable',
        });
        return;
      }
      const payload: HealthResponse = { status: 'ok', database: 'ok' };
      await this.json(route, 200, payload);
      return;
    }

    // 2. GET /api/config/public
    if (method === 'GET' && path === '/api/config/public') {
      await this.json(route, 200, this.publicConfig);
      return;
    }

    // 3. POST /api/auth/register
    if (method === 'POST' && path === '/api/auth/register') {
      const payload = body as Partial<RegisterRequest> | null;
      const username = (payload?.username ?? '').trim();
      const email = (payload?.email ?? '').trim().toLowerCase();
      if (this.users.some((u) => u.username.toLowerCase() === username.toLowerCase())) {
        await this.json(route, 409, {
          code: 'USERNAME_TAKEN',
          message: 'Username already taken',
        });
        return;
      }
      if (this.users.some((u) => u.email.toLowerCase() === email)) {
        await this.json(route, 409, {
          code: 'EMAIL_TAKEN',
          message: 'Email already registered',
        });
        return;
      }
      const nextId = Math.max(0, ...this.users.map((u) => u.id)) + 1;
      const preferredLanguage = payload?.preferred_language === 'en' ? 'en' : 'he';
      this.users.push({
        id: nextId,
        username,
        password: payload?.password ?? '',
        email,
        first_name: payload?.first_name ?? '',
        last_name: payload?.last_name ?? '',
        user_type: 'regular',
        preferred_language: preferredLanguage,
        free_allowance_used: 0,
        grace_until: null,
      });
      await this.json(route, 201, {
        status: 'succeed',
        user_id: nextId,
        username,
        user_type: 'regular',
        preferred_language: preferredLanguage,
      });
      return;
    }

    // 4. POST /api/auth/login
    if (method === 'POST' && path === '/api/auth/login') {
      const payload = body as { username?: string; password?: string } | null;
      const username = (payload?.username ?? '').trim();
      const password = payload?.password ?? '';
      const user = this.users.find((u) => u.username === username);
      if (!user || user.password !== password || user.user_type === 'inactive') {
        await this.json(route, 401, {
          code: 'INVALID_CREDENTIALS',
          message: 'Invalid credentials',
        });
        return;
      }
      this.activeUsername = user.username;
      this.activeSessionId = `sess-${user.username}-${Date.now()}`;
      const entitlement = this.computeEntitlement(user);
      const response: LoginResponse = {
        session_id: this.activeSessionId,
        preferred_language: user.preferred_language,
        contribution_level: entitlement.contribution_level,
        user: {
          id: user.id,
          username: user.username,
          email: user.email,
          first_name: user.first_name,
          last_name: user.last_name,
          user_type: user.user_type,
          preferred_language: user.preferred_language,
        },
      };
      await this.json(route, 200, response);
      return;
    }

    // 5. POST /api/auth/logout
    if (method === 'POST' && path === '/api/auth/logout') {
      if (this.logoutFailMode === 'abort') {
        await route.abort('failed');
        return;
      }
      if (this.logoutFailMode === '503') {
        await this.json(route, 503, {
          code: 'SERVICE_UNAVAILABLE',
          message: 'Logout server unavailable',
        });
        return;
      }
      const payload = body as { expected_session_id?: string | null } | null;
      const expected = payload?.expected_session_id ?? null;
      if (expected && this.activeSessionId && expected !== this.activeSessionId) {
        await this.json(route, 200, { revoked: false, reason: 'superseded' });
        return;
      }
      this.activeUsername = null;
      this.activeSessionId = null;
      await this.json(route, 200, { revoked: true, reason: 'revoked' });
      return;
    }

    // 6. GET /api/auth/me
    if (method === 'GET' && path === '/api/auth/me') {
      const user = this.getActiveUser();
      if (!user || !this.activeSessionId) {
        await this.json(route, 401, { code: 'UNAUTHORIZED', message: 'Not authenticated' });
        return;
      }
      const ent = this.computeEntitlement(user);
      const response: AuthMeResponse = {
        id: user.id,
        username: user.username,
        email: user.email,
        first_name: user.first_name,
        last_name: user.last_name,
        user_type: user.user_type,
        preferred_language: user.preferred_language,
        session_id: this.activeSessionId,
        contribution_level: ent.contribution_level,
      };
      await this.json(route, 200, response);
      return;
    }

    // All remaining routes require auth
    const user = this.getActiveUser();
    if (!user) {
      await this.json(route, 401, { code: 'UNAUTHORIZED', message: 'Authentication required' });
      return;
    }

    // 7. PATCH /api/me/preferences
    if (method === 'PATCH' && path === '/api/me/preferences') {
      const payload = body as { preferred_language?: 'he' | 'en' } | null;
      if (payload?.preferred_language === 'he' || payload?.preferred_language === 'en') {
        user.preferred_language = payload.preferred_language;
      }
      await this.json(route, 200, { preferred_language: user.preferred_language });
      return;
    }

    // 8. GET /api/me/entitlement
    if (method === 'GET' && path === '/api/me/entitlement') {
      await this.json(route, 200, this.computeEntitlement(user));
      return;
    }

    // 9. GET /api/me/uploads
    if (method === 'GET' && path === '/api/me/uploads') {
      this.myUploadsPollCount += 1;
      const list = this.uploadsByUser.get(user.username) ?? [];
      if (this.onGetMyUploads) {
        this.onGetMyUploads(this.myUploadsPollCount, list);
      }
      const ent = this.computeEntitlement(user);
      await this.json(route, 200, {
        uploads: list,
        entitlement: ent,
        contribution_level: ent.contribution_level,
      });
      return;
    }

    // 10. POST /api/uploads/validate
    if (method === 'POST' && path === '/api/uploads/validate') {
      const buf = req.postDataBuffer();
      const rawBody = buf ? buf.toString('utf8') : req.postData();
      const filename = extractFilenameFromMultipart(rawBody);
      const lower = filename.toLowerCase();
      if (!lower.endsWith('.gpx') && !lower.endsWith('.kml') && !lower.endsWith('.twl')) {
        await this.json(route, 400, {
          code: 'UNSUPPORTED_FORMAT',
          message: 'Unsupported file format',
        });
        return;
      }
      if (rawBody && rawBody.includes('INVALID_XML')) {
        await this.json(route, 400, {
          code: 'MALFORMED_XML',
          message: 'Malformed XML payload',
        });
        return;
      }
      const uploadId = `upl-${this.uploadCounter++}`;
      const trksegMatches = rawBody ? rawBody.match(/<trkseg>/gi) : null;
      const isMultiSegment =
        Boolean(rawBody?.includes('MULTI_SEG')) ||
        (trksegMatches !== null && trksegMatches.length > 1) ||
        lower.includes('multi');
      const segments: UploadPreviewSegmentSchema[] = isMultiSegment
        ? [
            {
              segment_index: 0,
              points: [
                { lat: 32.59, lng: 34.99, ele: 120 },
                { lat: 32.6, lng: 35.0, ele: 180 },
              ],
            },
            {
              segment_index: 1,
              points: [
                { lat: 32.605, lng: 35.005, ele: 210 },
                { lat: 32.612, lng: 35.012, ele: 260 },
              ],
            },
          ]
        : [
            {
              segment_index: 0,
              points: [
                { lat: 32.595, lng: 34.995, ele: 150 },
                { lat: 32.605, lng: 35.005, ele: 220 },
              ],
            },
          ];

      const draft: UploadValidateResponse = {
        upload_id: uploadId,
        filename,
        status: 'DRAFT',
        credit_state: 'NONE',
        point_count: segments.reduce((sum, seg) => sum + seg.points.length, 0),
        segments,
        expires_at: new Date(Date.now() + 30 * 60_000).toISOString(),
      };
      this.drafts.set(uploadId, draft);
      await this.json(route, 201, draft);
      return;
    }

    // 11. POST /api/uploads/:id/confirm
    const confirmMatch = /^\/api\/uploads\/([^/]+)\/confirm$/.exec(path);
    if (method === 'POST' && confirmMatch) {
      const uploadId = decodeURIComponent(confirmMatch[1]);
      const draft = this.drafts.get(uploadId);
      if (!draft) {
        await this.json(route, 404, { code: 'NOT_FOUND', message: 'Draft not found' });
        return;
      }
      const idempotencyKey = headers['idempotency-key'];
      if (!idempotencyKey) {
        await this.json(route, 400, { code: 'BAD_REQUEST', message: 'Missing Idempotency-Key' });
        return;
      }
      const payload = body as { overall_difficulty?: 1 | 2 | 3 } | null;
      const diff = payload?.overall_difficulty ?? 2;
      const nowIso = new Date().toISOString();
      const item: MyUploadItemSchema = {
        upload_id: uploadId,
        filename: draft.filename,
        status: 'PENDING',
        credit_state: 'PROVISIONAL',
        overall_difficulty: diff,
        submitted_at: nowIso,
        processed_at: null,
        rejection_code: null,
        safe_error_message: null,
        latest_ingestion_run: null,
      };
      const existing = this.uploadsByUser.get(user.username) ?? [];
      this.uploadsByUser.set(user.username, [item, ...existing]);
      this.drafts.delete(uploadId);

      const ent = this.computeEntitlement(user);
      const response: UploadConfirmResponse = {
        upload_id: uploadId,
        filename: draft.filename,
        status: 'PENDING',
        credit_state: 'PROVISIONAL',
        overall_difficulty: diff,
        accepted_at: nowIso,
        entitlement: ent,
      };
      await this.json(route, 202, response);
      return;
    }

    // 12. DELETE /api/uploads/:id
    const deleteDraftMatch = /^\/api\/uploads\/([^/]+)$/.exec(path);
    if (method === 'DELETE' && deleteDraftMatch) {
      const uploadId = decodeURIComponent(deleteDraftMatch[1]);
      this.drafts.delete(uploadId);
      await this.json(route, 200, { upload_id: uploadId, deleted: true });
      return;
    }

    // 13. POST /api/routes
    if (method === 'POST' && path === '/api/routes') {
      const payload = body as RouteCreateRequest;
      const behavior = this.nextRouteBehaviors.shift();
      if (behavior?.delayMs) {
        await sleep(behavior.delayMs);
      }

      // Replay check before entitlement consumption
      const cached = this.completedRouteRequests.get(payload.request_id);
      if (cached && !behavior) {
        await this.json(route, 200, { ...cached, replayed: true });
        return;
      }

      if (behavior?.commitBeforeAbort) {
        const ent = this.computeEntitlement(user);
        if (!ent.admin_exempt && !ent.contribution_eligible && ent.free_allowance_remaining > 0) {
          user.free_allowance_used += 1;
        }
        const segments =
          behavior.segments ??
          defaultRouteSegments(
            payload.start_lat,
            payload.start_lng,
            payload.end_lat,
            payload.end_lng,
          );
        this.completedRouteRequests.set(payload.request_id, {
          request_id: payload.request_id,
          segments,
          replayed: false,
        });
        await route.abort('failed');
        return;
      }

      if (behavior?.abort) {
        await route.abort('failed');
        return;
      }
      if (behavior?.status && behavior.status >= 400) {
        const extraHeaders: Record<string, string> = {};
        if (behavior.retryAfterSeconds !== undefined) {
          extraHeaders['Retry-After'] = String(behavior.retryAfterSeconds);
        }
        await this.json(
          route,
          behavior.status,
          {
            code: behavior.code ?? 'ROUTING_PROVIDER_ERROR',
            message: behavior.message ?? 'Routing failed',
          },
          extraHeaders,
        );
        return;
      }

      const ent = this.computeEntitlement(user);
      if (!ent.allowed) {
        await this.json(route, 403, {
          code: 'ROUTE_NOT_ALLOWED',
          message: 'Route planning locked',
        });
        return;
      }

      if (!ent.admin_exempt && !ent.contribution_eligible && ent.free_allowance_remaining > 0) {
        user.free_allowance_used += 1;
      }

      const segments =
        behavior?.segments ??
        defaultRouteSegments(
          payload.start_lat,
          payload.start_lng,
          payload.end_lat,
          payload.end_lng,
        );

      const response: RouteCreateResponse = {
        request_id: payload.request_id,
        segments,
        replayed: false,
        ...(payload.include_diagnostics
          ? {
              diagnostics: {
                algorithm: 'pgr_dijkstra',
                branch: 'connected',
                cost_mode: 'distance',
                entry_node_id: 501,
                exit_node_id: 502,
                entry_distance_m: 42.5,
                exit_distance_m: 38.2,
                graph_revision: this.graphRevision,
                internal_query_ms: 14.3,
                external_latency_ms: 88.6,
              },
            }
          : {}),
      };
      this.completedRouteRequests.set(payload.request_id, response);
      await this.json(route, 200, response);
      return;
    }

    // 14. GET /api/map/search
    if (method === 'GET' && path === '/api/map/search') {
      const q = (searchParams['q'] ?? '').trim();
      const lang = searchParams['lang'] ?? null;
      const custom = this.searchHandler ? this.searchHandler(q, lang) : null;
      if (custom?.delayMs) {
        await sleep(custom.delayMs);
      }
      if (custom?.status && custom.status >= 400) {
        const extraHeaders: Record<string, string> = {};
        if (custom.retryAfterSeconds !== undefined) {
          extraHeaders['Retry-After'] = String(custom.retryAfterSeconds);
        }
        await this.json(
          route,
          custom.status,
          {
            code: custom.code ?? 'GEOCODING_PROVIDER_ERROR',
            message: 'Search error',
          },
          extraHeaders,
        );
        return;
      }
      const results = custom?.results ?? this.defaultSearchResults(q);
      const response: LocationSearchResponse = { query: q, results };
      await this.json(route, 200, response);
      return;
    }

    // 15. GET /api/network/edges
    if (method === 'GET' && path === '/api/network/edges') {
      const zoom = Number(searchParams['zoom'] ?? '13');
      if (zoom < this.publicConfig.network_layer_min_zoom) {
        await this.json(route, 200, {
          edges: [],
          graph_revision: this.graphRevision,
          truncated: false,
        });
        return;
      }
      await this.json(route, 200, {
        edges: this.networkEdges,
        graph_revision: this.graphRevision,
        truncated: this.networkEdgesTruncated,
      });
      return;
    }

    // 16 & 17. GET/PUT /api/network/edges/:id/rating
    const ratingMatch = /^\/api\/network\/edges\/(\d+)\/rating$/.exec(path);
    if (ratingMatch) {
      const edgeId = Number(ratingMatch[1]);
      const edge = this.networkEdges.find((e) => e.edge_id === edgeId);
      if (!edge) {
        await this.json(route, 404, { code: 'NOT_FOUND', message: 'Edge not found' });
        return;
      }
      const ratingKey = `${user.username}:${edgeId}`;
      if (method === 'GET') {
        const resp: EdgeRatingResponse = {
          edge_id: edge.edge_id,
          avg_difficulty: edge.avg_difficulty,
          display_level: edge.display_level,
          report_count: edge.report_count,
          user_rating: this.userEdgeRatings.get(ratingKey) ?? null,
          graph_revision: this.graphRevision,
        };
        await this.json(route, 200, resp);
        return;
      }
      if (method === 'PUT') {
        if (this.edgeRatingSaveError) {
          const err = this.edgeRatingSaveError;
          this.edgeRatingSaveError = null;
          const extraHeaders: Record<string, string> = {};
          if (err.retryAfterSeconds !== undefined) {
            extraHeaders['Retry-After'] = String(err.retryAfterSeconds);
          }
          await this.json(
            route,
            err.status,
            { code: err.code, message: 'Failed to save rating' },
            extraHeaders,
          );
          return;
        }
        const payload = body as { difficulty: DifficultyLevel };
        const hadPrior = this.userEdgeRatings.has(ratingKey);
        this.userEdgeRatings.set(ratingKey, payload.difficulty);
        if (!hadPrior) {
          edge.report_count += 1;
        }
        edge.avg_difficulty = Number(payload.difficulty.toFixed(1));
        edge.display_level = payload.difficulty;
        this.graphRevision += 1;
        const resp: EdgeRatingResponse = {
          edge_id: edge.edge_id,
          avg_difficulty: edge.avg_difficulty,
          display_level: edge.display_level,
          report_count: edge.report_count,
          user_rating: payload.difficulty,
          graph_revision: this.graphRevision,
        };
        await this.json(route, 200, resp);
        return;
      }
    }

    // Admin routes (require user_type === 'system')
    if (path.startsWith('/api/admin/')) {
      if (user.user_type !== 'system') {
        await this.json(route, 403, { code: 'FORBIDDEN', message: 'Admin access required' });
        return;
      }

      // 18. GET /api/admin/config
      if (method === 'GET' && path === '/api/admin/config') {
        await this.json(route, 200, this.adminConfig);
        return;
      }

      // 19. PUT /api/admin/config
      if (method === 'PUT' && path === '/api/admin/config') {
        if (this.adminConfigSaveError) {
          const err = this.adminConfigSaveError;
          this.adminConfigSaveError = null;
          await this.json(route, err.status, {
            code: err.code,
            message: 'Validation failed',
          });
          return;
        }
        const payload = body as AdminConfigUpdateRequest;
        this.adminConfig = {
          ...payload,
          updated_at: new Date().toISOString(),
          updated_by: user.id,
        };
        await this.json(route, 200, this.adminConfig);
        return;
      }

      // 20. GET /api/admin/users
      if (method === 'GET' && path === '/api/admin/users') {
        const users: AdminUserSchema[] = this.users.map((u) => ({
          id: u.id,
          username: u.username,
          first_name: u.first_name,
          last_name: u.last_name,
          email: u.email,
          user_type: u.user_type,
        }));
        await this.json(route, 200, { users });
        return;
      }

      // 21. GET /api/admin/network/edges
      if (method === 'GET' && path === '/api/admin/network/edges') {
        if (this.adminMapDelayMs > 0) {
          await sleep(this.adminMapDelayMs);
        }
        const etag = `"edges-rev-${this.graphRevision}"`;
        if (this.allow304 && headers['if-none-match'] === etag) {
          await route.fulfill({ status: 304, headers: { ETag: etag } });
          return;
        }
        const payload: AdminNetworkEdgesGeoJsonResponse = {
          type: 'FeatureCollection',
          graph_revision: this.graphRevision,
          features: this.networkEdges.map((edge) => ({
            type: 'Feature',
            id: edge.edge_id,
            geometry: {
              type: 'LineString',
              coordinates: edge.points.map((p) => [p.lng, p.lat]),
            },
            properties: {
              edge_id: edge.edge_id,
              avg_difficulty: edge.avg_difficulty,
              display_level: edge.display_level,
              report_count: edge.report_count,
              length_m: edge.length_m,
            },
          })),
        };
        await this.json(route, 200, payload, { ETag: etag });
        return;
      }

      // 22. GET /api/admin/network/nodes
      if (method === 'GET' && path === '/api/admin/network/nodes') {
        if (this.adminMapDelayMs > 0) {
          await sleep(this.adminMapDelayMs);
        }
        const etag = `"nodes-rev-${this.graphRevision}-${this.adminSingleNode ? 'single' : 'multi'}"`;
        if (this.allow304 && headers['if-none-match'] === etag) {
          await route.fulfill({ status: 304, headers: { ETag: etag } });
          return;
        }
        const allNodes = [
          {
            type: 'Feature' as const,
            id: 501,
            geometry: { type: 'Point' as const, coordinates: [35.0, 32.6, 245.5] as [number, number, number] },
            properties: { node_id: 501, ele: 245.5 },
          },
          {
            type: 'Feature' as const,
            id: 502,
            geometry: { type: 'Point' as const, coordinates: [35.008, 32.604, 312] as [number, number, number] },
            properties: { node_id: 502, ele: 312 },
          },
        ];
        const payload: AdminNetworkNodesGeoJsonResponse = {
          type: 'FeatureCollection',
          graph_revision: this.graphRevision,
          features: this.adminSingleNode ? [allNodes[0]] : allNodes,
        };
        await this.json(route, 200, payload, { ETag: etag });
        return;
      }

      // 23. POST /api/admin/imports
      if (method === 'POST' && path === '/api/admin/imports') {
        if (this.batchImportConflict) {
          this.batchImportConflict = false;
          await this.json(route, 409, {
            code: 'BATCH_IMPORT_ALREADY_RUNNING',
            message: 'Batch import already running',
          });
          return;
        }
        const payload = body as { source?: BatchImportSource } | null;
        const source: BatchImportSource = payload?.source === 'server' ? 'server' : 'cloud';
        const ack: BatchImportStatusResponse = {
          batch_id: `batch-${source}-${this.batchCounter++}`,
          source,
          status: 'QUEUED',
          total_files: source === 'cloud' ? 12 : 7,
          imported_count: 0,
          skipped_count: 0,
          failed_count: 0,
          started_at: new Date().toISOString(),
          finished_at: null,
        };
        await this.json(route, 202, ack);
        return;
      }
    }

    await this.json(route, 404, {
      code: 'NOT_FOUND',
      message: `Unmocked endpoint ${method} ${path}`,
    });
  }

  private defaultSearchResults(query: string): LocationSearchResultSchema[] {
    if (!query || query.toLowerCase().includes('nowhere') || query.includes('איןתוצאות')) {
      return [];
    }
    if (query.includes('כרמל') || query.toLowerCase().includes('carmel')) {
      return [
        {
          place_id: 'place-carmel-1',
          display_name: 'הר הכרמל / Mount Carmel',
          address: 'Haifa District, Israel',
          category: 'peak',
          lat: 32.725432,
          lng: 35.035123,
        },
        {
          place_id: 'place-carmel-2',
          display_name: 'נחל אורן / Nahal Oren',
          address: 'Carmel Forest, Israel',
          category: 'valley',
          lat: 32.712345,
          lng: 34.985678,
        },
      ];
    }
    return [
      {
        place_id: 'place-ramon-1',
        display_name: 'Mitzpe Ramon',
        address: 'Negev, Israel',
        category: 'town',
        lat: 30.609444,
        lng: 34.801111,
      },
    ];
  }

  private async json(
    route: Route,
    status: number,
    payload: unknown,
    extraHeaders?: Record<string, string>,
  ): Promise<void> {
    await route.fulfill({
      status,
      contentType: 'application/json; charset=utf-8',
      headers: extraHeaders,
      body: JSON.stringify(payload),
    });
  }
}

export async function installMockApi(
  target: Page | BrowserContext,
  options: MockApiOptions = {},
): Promise<MockApiController> {
  const controller = new MockApiController(options);

  await target.route('https://israelhiking.osm.org.il/**', async (route) => {
    controller.tileRequestCount += 1;
    await route.fulfill({
      status: 200,
      contentType: 'image/png',
      body: TRANSPARENT_PNG_1X1,
    });
  });

  await target.route('**/api/**', async (route) => {
    await controller.handleApiRoute(route);
  });

  return controller;
}
