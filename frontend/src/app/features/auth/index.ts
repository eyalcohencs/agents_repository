export { AUTH_I18N_SCOPE, provideAuthI18n, registerAuthI18nScope } from './auth-i18n';
export { AUTH_ROUTES } from './auth.routes';
export {
  MAX_EMAIL_LENGTH,
  MAX_NAME_LENGTH,
  MIN_EMAIL_LENGTH,
  PASSWORD_ALLOWED_PATTERN,
  PASSWORD_DIGIT_PATTERN,
  PASSWORD_LOWER_PATTERN,
  PASSWORD_SPECIAL_PATTERN,
  PASSWORD_UPPER_PATTERN,
  USERNAME_PATTERN,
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
  type RegisterChecklistItem,
  type RegisterChecklistRuleId,
  type RegisterFormValues,
} from './auth-validators';
export { LoginPageComponent } from './login-page.component';
export { RegisterPageComponent } from './register-page.component';
