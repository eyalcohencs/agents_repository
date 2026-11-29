import { HttpErrorResponse } from '@angular/common/http';
import { Injectable, inject, signal } from '@angular/core';
import type { ErrorResponse } from '../../api-client';
import { errorCodeToI18nKey } from '../../shared/contracts';
import { I18nService } from '../i18n';

export interface NormalizedApiError {
  readonly status: number;
  readonly code: string;
  readonly i18nKey: string;
  readonly message: string;
  readonly retryAfterSeconds: number | null;
  readonly details: Record<string, unknown> | unknown[] | null;
  readonly original: unknown;
}

const NORMALIZED_ERROR_SYMBOL = Symbol('OnTrackNormalizedApiError');

type AnnotatedError = object & {
  [NORMALIZED_ERROR_SYMBOL]?: NormalizedApiError;
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function parseRetryAfterHeader(headerValue: string | null): number | null {
  if (!headerValue) {
    return null;
  }
  const trimmed = headerValue.trim();
  if (/^\d+$/.test(trimmed)) {
    const seconds = Number.parseInt(trimmed, 10);
    return Number.isFinite(seconds) && seconds >= 0 ? seconds : null;
  }
  const dateMs = Date.parse(trimmed);
  if (!Number.isNaN(dateMs)) {
    const deltaSeconds = Math.ceil((dateMs - Date.now()) / 1000);
    return deltaSeconds > 0 ? deltaSeconds : 0;
  }
  return null;
}

function extractRetryAfterFromDetails(
  details: Record<string, unknown> | unknown[] | null,
): number | null {
  if (!details || Array.isArray(details)) {
    return null;
  }
  const raw = details['retry_after_seconds'];
  if (typeof raw === 'number' && Number.isFinite(raw) && raw >= 0) {
    return Math.ceil(raw);
  }
  return null;
}

function defaultCodeForStatus(status: number): string {
  switch (status) {
    case 0:
    case 503:
      return 'SERVICE_UNAVAILABLE';
    case 400:
      return 'BAD_REQUEST';
    case 401:
      return 'UNAUTHORIZED';
    case 403:
      return 'FORBIDDEN';
    case 404:
      return 'NOT_FOUND';
    case 405:
      return 'METHOD_NOT_ALLOWED';
    case 409:
      return 'CONFLICT';
    case 422:
      return 'VALIDATION_ERROR';
    case 429:
      return 'RATE_LIMITED';
    default:
      return 'INTERNAL_ERROR';
  }
}

@Injectable({ providedIn: 'root' })
export class ApiErrorService {
  private readonly i18n = inject(I18nService);
  private readonly lastErrorSignal = signal<NormalizedApiError | null>(null);

  readonly lastError = this.lastErrorSignal.asReadonly();

  parseHttpError(error: unknown): NormalizedApiError {
    if (error instanceof HttpErrorResponse) {
      const body = this.extractErrorBody(error.error);
      const status = error.status;
      const details = body?.details ?? null;
      const rawCode =
        status === 429
          ? (body?.code?.trim() || 'RATE_LIMITED')
          : (body?.code?.trim() || defaultCodeForStatus(status));

      const retryAfterSeconds =
        status === 429
          ? (parseRetryAfterHeader(error.headers?.get('Retry-After') ?? null) ??
            extractRetryAfterFromDetails(details))
          : extractRetryAfterFromDetails(details);

      const baseKey = errorCodeToI18nKey(rawCode);
      const useRetryKey =
        status === 429 &&
        rawCode === 'RATE_LIMITED' &&
        retryAfterSeconds !== null &&
        retryAfterSeconds > 0;
      const i18nKey = useRetryKey ? 'shared.errors.RATE_LIMITED_RETRY' : baseKey;

      const message = useRetryKey
        ? this.i18n.translate(i18nKey, { seconds: retryAfterSeconds })
        : this.translateWithFallback(i18nKey);

      return {
        status,
        code: rawCode,
        i18nKey,
        message,
        retryAfterSeconds,
        details,
        original: error,
      };
    }

    const fallbackKey = errorCodeToI18nKey('INTERNAL_ERROR');
    return {
      status: 0,
      code: 'INTERNAL_ERROR',
      i18nKey: fallbackKey,
      message: this.i18n.translate(fallbackKey),
      retryAfterSeconds: null,
      details: null,
      original: error,
    };
  }

  recordAndAttach(error: unknown): NormalizedApiError {
    const normalized = this.parseHttpError(error);
    this.lastErrorSignal.set(normalized);
    if (typeof error === 'object' && error !== null) {
      (error as AnnotatedError)[NORMALIZED_ERROR_SYMBOL] = normalized;
    }
    return normalized;
  }

  getNormalizedError(error: unknown): NormalizedApiError {
    if (typeof error === 'object' && error !== null) {
      const attached = (error as AnnotatedError)[NORMALIZED_ERROR_SYMBOL];
      if (attached) {
        return attached;
      }
    }
    return this.parseHttpError(error);
  }

  clearLastError(): void {
    this.lastErrorSignal.set(null);
  }

  private translateWithFallback(key: string): string {
    if (this.i18n.hasKey(key)) {
      return this.i18n.translate(key);
    }
    return this.i18n.translate('shared.errors.INTERNAL_ERROR');
  }

  private extractErrorBody(payload: unknown): Partial<ErrorResponse> | null {
    if (isRecord(payload)) {
      const code = typeof payload['code'] === 'string' ? payload['code'] : undefined;
      const message = typeof payload['message'] === 'string' ? payload['message'] : undefined;
      const rawDetails = payload['details'];
      const details =
        isRecord(rawDetails) || Array.isArray(rawDetails)
          ? (rawDetails as Record<string, unknown> | unknown[])
          : null;
      return { code, message, details };
    }
    return null;
  }
}
