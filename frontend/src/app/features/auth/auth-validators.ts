import type { AbstractControl, ValidationErrors, ValidatorFn } from '@angular/forms';

export const USERNAME_PATTERN = /^[A-Za-z]{4,32}$/;
export const PASSWORD_ALLOWED_PATTERN = /^[A-Za-z0-9@$!%*?&]{4,16}$/;
export const PASSWORD_LOWER_PATTERN = /[a-z]/;
export const PASSWORD_UPPER_PATTERN = /[A-Z]/;
export const PASSWORD_DIGIT_PATTERN = /[0-9]/;
export const PASSWORD_SPECIAL_PATTERN = /[@$!%*?&]/;

export const MAX_NAME_LENGTH = 16;
export const MIN_EMAIL_LENGTH = 3;
export const MAX_EMAIL_LENGTH = 50;

export interface RegisterFormValues {
  readonly first_name: string;
  readonly last_name: string;
  readonly email: string;
  readonly username: string;
  readonly password: string;
}

export type RegisterChecklistRuleId =
  | 'first_name'
  | 'last_name'
  | 'email'
  | 'username'
  | 'password';

export interface RegisterChecklistItem {
  readonly id: RegisterChecklistRuleId;
  readonly labelKey: string;
  readonly valid: boolean;
}

/**
 * Rejects NUL (0x00) and ASCII control characters (0x00-0x1f, 0x7f),
 * matching `backend/app/contracts/schemas.py::_reject_control_chars`.
 */
export function hasAsciiControlChars(value: string): boolean {
  for (let i = 0; i < value.length; i++) {
    const code = value.charCodeAt(i);
    if (code <= 0x1f || code === 0x7f) {
      return true;
    }
  }
  return false;
}

/**
 * Matches `backend/app/contracts/schemas.py::_validate_non_empty_name`:
 * raw length <= 16, trimmed length 1..16, no ASCII control characters.
 */
export function isValidName(value: unknown): boolean {
  if (typeof value !== 'string' || hasAsciiControlChars(value)) {
    return false;
  }
  if (value.length > MAX_NAME_LENGTH) {
    return false;
  }
  const trimmed = value.trim();
  return trimmed.length >= 1 && trimmed.length <= MAX_NAME_LENGTH;
}

/**
 * Matches `backend/app/contracts/schemas.py::_validate_email_format`:
 * trimmed 3..50 chars, raw length <= 50, no whitespace/control chars, single '@',
 * non-empty local and domain, '.' in domain, no leading/trailing '.' or '..'.
 */
export function isValidEmail(value: unknown): boolean {
  if (typeof value !== 'string' || hasAsciiControlChars(value)) {
    return false;
  }
  if (value.length > MAX_EMAIL_LENGTH) {
    return false;
  }
  const cleaned = value.trim();
  if (
    cleaned.length < MIN_EMAIL_LENGTH ||
    cleaned.length > MAX_EMAIL_LENGTH ||
    /\s/.test(cleaned)
  ) {
    return false;
  }
  const atIndex = cleaned.indexOf('@');
  if (atIndex <= 0) {
    return false;
  }
  const domain = cleaned.slice(atIndex + 1);
  if (
    !domain ||
    domain.includes('@') ||
    !domain.includes('.') ||
    domain.startsWith('.') ||
    domain.endsWith('.') ||
    domain.includes('..')
  ) {
    return false;
  }
  return true;
}

/**
 * Matches `backend/app/contracts/schemas.py::RegisterRequest._check_username`:
 * 4..32 English letters only (`^[A-Za-z]{4,32}$`), no control characters.
 */
export function isValidUsername(value: unknown): boolean {
  if (typeof value !== 'string' || hasAsciiControlChars(value)) {
    return false;
  }
  return USERNAME_PATTERN.test(value);
}

/**
 * Matches `backend/app/contracts/schemas.py::RegisterRequest._check_password`:
 * 4..16 characters strictly from `[A-Za-z0-9@$!%*?&]` containing at least
 * one lowercase letter, one uppercase letter, one digit, and one of `@$!%*?&`.
 */
export function isValidPassword(value: unknown): boolean {
  if (typeof value !== 'string' || hasAsciiControlChars(value)) {
    return false;
  }
  if (!PASSWORD_ALLOWED_PATTERN.test(value)) {
    return false;
  }
  return (
    PASSWORD_LOWER_PATTERN.test(value) &&
    PASSWORD_UPPER_PATTERN.test(value) &&
    PASSWORD_DIGIT_PATTERN.test(value) &&
    PASSWORD_SPECIAL_PATTERN.test(value)
  );
}

export const otNameValidator: ValidatorFn = (
  control: AbstractControl,
): ValidationErrors | null => {
  return isValidName(control.value) ? null : { otName: true };
};

export const otEmailValidator: ValidatorFn = (
  control: AbstractControl,
): ValidationErrors | null => {
  return isValidEmail(control.value) ? null : { otEmail: true };
};

export const otUsernameValidator: ValidatorFn = (
  control: AbstractControl,
): ValidationErrors | null => {
  return isValidUsername(control.value) ? null : { otUsername: true };
};

export const otPasswordValidator: ValidatorFn = (
  control: AbstractControl,
): ValidationErrors | null => {
  return isValidPassword(control.value) ? null : { otPassword: true };
};

export function evaluateRegisterChecklist(values: RegisterFormValues): readonly RegisterChecklistItem[] {
  return [
    {
      id: 'first_name',
      labelKey: 'auth.register.checklist.firstName',
      valid: isValidName(values.first_name),
    },
    {
      id: 'last_name',
      labelKey: 'auth.register.checklist.lastName',
      valid: isValidName(values.last_name),
    },
    {
      id: 'email',
      labelKey: 'auth.register.checklist.email',
      valid: isValidEmail(values.email),
    },
    {
      id: 'username',
      labelKey: 'auth.register.checklist.username',
      valid: isValidUsername(values.username),
    },
    {
      id: 'password',
      labelKey: 'auth.register.checklist.password',
      valid: isValidPassword(values.password),
    },
  ];
}
