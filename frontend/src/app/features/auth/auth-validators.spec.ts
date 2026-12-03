import { FormControl } from '@angular/forms';
import { describe, expect, it } from 'vitest';
import {
  evaluateRegisterChecklist,
  hasAsciiControlChars,
  isValidEmail,
  isValidName,
  isValidPassword,
  isValidUsername,
  otEmailValidator,
  otNameValidator,
  otPasswordValidator,
  otUsernameValidator,
} from './auth-validators';

describe('Auth validators (FR-001, AC-1, AC-2)', () => {
  describe('hasAsciiControlChars', () => {
    it('detects NUL, control characters 0x00..0x1f, and DEL 0x7f', () => {
      expect(hasAsciiControlChars('normal text')).toBe(false);
      expect(hasAsciiControlChars('אייל כהן')).toBe(false);
      expect(hasAsciiControlChars('abc\x00def')).toBe(true);
      expect(hasAsciiControlChars('abc\ndef')).toBe(true);
      expect(hasAsciiControlChars('abc\x1fdef')).toBe(true);
      expect(hasAsciiControlChars('abc\x7fdef')).toBe(true);
    });
  });

  describe('isValidName & otNameValidator', () => {
    it('accepts trimmed 1..16 characters without control chars', () => {
      expect(isValidName('A')).toBe(true);
      expect(isValidName('Eyal')).toBe(true);
      expect(isValidName('אייל')).toBe(true);
      expect(isValidName('1234567890123456')).toBe(true);
      expect(isValidName('  Eyal  ')).toBe(true);
    });

    it('rejects empty, whitespace-only, >16 raw length, control chars, and non-strings', () => {
      expect(isValidName('')).toBe(false);
      expect(isValidName('   ')).toBe(false);
      expect(isValidName('12345678901234567')).toBe(false); // 17 chars (AC-2)
      expect(isValidName(' 1234567890123456')).toBe(false); // raw length 17
      expect(isValidName('Eyal\x00')).toBe(false);
      expect(isValidName('Eyal\n')).toBe(false);
      expect(isValidName(null)).toBe(false);
    });

    it('returns validation error from Angular ValidatorFn when invalid', () => {
      const control = new FormControl('12345678901234567', [otNameValidator]);
      expect(control.errors).toEqual({ otName: true });
      control.setValue('Eyal');
      expect(control.errors).toBeNull();
    });
  });

  describe('isValidEmail & otEmailValidator', () => {
    it('accepts valid email addresses up to 50 chars', () => {
      expect(isValidEmail('a@b.c')).toBe(true);
      expect(isValidEmail('eyal.cohen+4x4@example.co.il')).toBe(true);
      expect(isValidEmail('  eyal@example.com  ')).toBe(true);
    });

    it('rejects malformed emails, spaces inside, double dots, >50 chars, and control chars', () => {
      expect(isValidEmail('')).toBe(false);
      expect(isValidEmail('a@')).toBe(false);
      expect(isValidEmail('ab')).toBe(false);
      expect(isValidEmail('@example.com')).toBe(false);
      expect(isValidEmail('eyal@localhost')).toBe(false);
      expect(isValidEmail('eyal@.example.com')).toBe(false);
      expect(isValidEmail('eyal@example.com.')).toBe(false);
      expect(isValidEmail('eyal@example..com')).toBe(false);
      expect(isValidEmail('eyal@a@b.com')).toBe(false);
      expect(isValidEmail('eyal cohen@example.com')).toBe(false);
      expect(isValidEmail('eyal\x00@example.com')).toBe(false);
      expect(isValidEmail(`${'a'.repeat(40)}@example.com`)).toBe(false); // 52 chars
    });

    it('integrates cleanly with FormControl', () => {
      const control = new FormControl('invalid', [otEmailValidator]);
      expect(control.errors).toEqual({ otEmail: true });
      control.setValue('eyal@example.com');
      expect(control.errors).toBeNull();
    });
  });

  describe('isValidUsername & otUsernameValidator', () => {
    it('accepts 4..32 English letters only', () => {
      expect(isValidUsername('Eyal')).toBe(true);
      expect(isValidUsername('a'.repeat(32))).toBe(true);
      expect(isValidUsername('OffRoadRider')).toBe(true);
    });

    it('rejects digits, underscores, Hebrew, <4 chars, >32 chars, and spaces (AC-2)', () => {
      expect(isValidUsername('abc')).toBe(false);
      expect(isValidUsername('a'.repeat(33))).toBe(false);
      expect(isValidUsername('user123')).toBe(false); // AC-2
      expect(isValidUsername('user_name')).toBe(false);
      expect(isValidUsername('user name')).toBe(false);
      expect(isValidUsername('אייללל')).toBe(false);
      expect(isValidUsername('user\x7f')).toBe(false);
    });

    it('integrates cleanly with FormControl', () => {
      const control = new FormControl('user123', [otUsernameValidator]);
      expect(control.errors).toEqual({ otUsername: true });
      control.setValue('EyalRider');
      expect(control.errors).toBeNull();
    });
  });

  describe('isValidPassword & otPasswordValidator', () => {
    it('accepts 4..16 chars with lower, upper, digit, and one of @$!%*?&', () => {
      expect(isValidPassword('Aa1@')).toBe(true);
      expect(isValidPassword('Pass1!')).toBe(true);
      expect(isValidPassword('Abcd1234$!%*?&Aa')).toBe(true); // 16 chars
    });

    it('rejects <4 chars, >16 chars, missing character classes, and disallowed specials like # (AC-2)', () => {
      expect(isValidPassword('Aa1')).toBe(false); // 3 chars (AC-2)
      expect(isValidPassword('Aa1@5678901234567')).toBe(false); // 17 chars (AC-2)
      expect(isValidPassword('aa1@')).toBe(false); // missing uppercase (AC-2)
      expect(isValidPassword('AA1@')).toBe(false); // missing lowercase
      expect(isValidPassword('Aa@@')).toBe(false); // missing digit (AC-2)
      expect(isValidPassword('Aa12')).toBe(false); // missing special
      expect(isValidPassword('Aa1#')).toBe(false); // disallowed special '#' (AC-2)
      expect(isValidPassword('Aa1@ ')).toBe(false); // space disallowed
      expect(isValidPassword('Aa1@\n')).toBe(false); // control char
    });

    it('integrates cleanly with FormControl', () => {
      const control = new FormControl('Aa1#', [otPasswordValidator]);
      expect(control.errors).toEqual({ otPassword: true });
      control.setValue('Pass1!');
      expect(control.errors).toBeNull();
    });
  });

  describe('evaluateRegisterChecklist', () => {
    it('evaluates all 5 rules independently', () => {
      const partial = evaluateRegisterChecklist({
        first_name: 'Eyal',
        last_name: '',
        email: 'eyal@example.com',
        username: 'user123',
        password: 'Pass1!',
      });

      expect(partial.map((item) => [item.id, item.valid])).toEqual([
        ['first_name', true],
        ['last_name', false],
        ['email', true],
        ['username', false],
        ['password', true],
      ]);
    });
  });
});
