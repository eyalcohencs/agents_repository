export interface LegalContentVerificationResult {
  readonly ok: boolean;
  readonly errors: readonly string[];
}

export function verifyLegalContentSource(sourceText: string): LegalContentVerificationResult;
