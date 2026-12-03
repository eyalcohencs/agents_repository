#!/usr/bin/env node
/**
 * Standalone AC-98 production build guard for bilingual Privacy & Terms legal copy.
 *
 * Exits with code 1 if:
 * - `LEGAL_CONTENT_IS_PLACEHOLDER` is not explicitly `false`, OR
 * - Placeholder sentinel copy appears in either `he` or `en` legal content, OR
 * - Either `he` or `en` has fewer than 9 non-empty sections (`title` + `body`).
 *
 * Usage:
 *   node src/app/features/legal/verify-legal-content.mjs [path/to/legal-content.ts]
 */
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const EXPECTED_SECTIONS = 9;
const SENTINEL_MARKERS = [
  'PLACEHOLDER_LEGAL_COPY',
  'TODO_LEGAL_REVIEW',
  'נוסח_משפטי_זמני',
  'lorem ipsum',
];

function findMatchingBrace(source, openBraceIndex) {
  let depth = 0;
  let quote = null;
  let escaped = false;
  let inLineComment = false;
  let inBlockComment = false;

  for (let i = openBraceIndex; i < source.length; i++) {
    const ch = source[i];
    const next = source[i + 1];

    if (inLineComment) {
      if (ch === '\n') inLineComment = false;
      continue;
    }
    if (inBlockComment) {
      if (ch === '*' && next === '/') {
        inBlockComment = false;
        i += 1;
      }
      continue;
    }
    if (quote) {
      if (escaped) {
        escaped = false;
      } else if (ch === '\\') {
        escaped = true;
      } else if (ch === quote) {
        quote = null;
      }
      continue;
    }

    if (ch === '/' && next === '/') {
      inLineComment = true;
      i += 1;
      continue;
    }
    if (ch === '/' && next === '*') {
      inBlockComment = true;
      i += 1;
      continue;
    }
    if (ch === "'" || ch === '"' || ch === '`') {
      quote = ch;
      continue;
    }

    if (ch === '{') {
      depth += 1;
    } else if (ch === '}') {
      depth -= 1;
      if (depth === 0) {
        return i;
      }
    }
  }
  return -1;
}

function findMatchingBracket(source, openBracketIndex) {
  let depth = 0;
  let quote = null;
  let escaped = false;
  let inLineComment = false;
  let inBlockComment = false;

  for (let i = openBracketIndex; i < source.length; i++) {
    const ch = source[i];
    const next = source[i + 1];

    if (inLineComment) {
      if (ch === '\n') inLineComment = false;
      continue;
    }
    if (inBlockComment) {
      if (ch === '*' && next === '/') {
        inBlockComment = false;
        i += 1;
      }
      continue;
    }
    if (quote) {
      if (escaped) {
        escaped = false;
      } else if (ch === '\\') {
        escaped = true;
      } else if (ch === quote) {
        quote = null;
      }
      continue;
    }

    if (ch === '/' && next === '/') {
      inLineComment = true;
      i += 1;
      continue;
    }
    if (ch === '/' && next === '*') {
      inBlockComment = true;
      i += 1;
      continue;
    }
    if (ch === "'" || ch === '"' || ch === '`') {
      quote = ch;
      continue;
    }

    if (ch === '[') {
      depth += 1;
    } else if (ch === ']') {
      depth -= 1;
      if (depth === 0) {
        return i;
      }
    }
  }
  return -1;
}

function extractObjectLiteralBlock(source, anchorRegex) {
  const match = anchorRegex.exec(source);
  if (!match) {
    return null;
  }
  const startIndex = source.indexOf('{', match.index + match[0].length - 1);
  if (startIndex === -1) {
    return null;
  }
  const endIndex = findMatchingBrace(source, startIndex);
  if (endIndex === -1) {
    return null;
  }
  return source.slice(startIndex, endIndex + 1);
}

function extractSectionsArray(langBlock) {
  const match = /\bsections\s*:\s*\[/.exec(langBlock);
  if (!match) {
    return [];
  }
  const openBracket = langBlock.indexOf('[', match.index);
  const closeBracket = findMatchingBracket(langBlock, openBracket);
  if (closeBracket === -1) {
    return [];
  }
  const arrayBody = langBlock.slice(openBracket + 1, closeBracket);
  const items = [];
  let cursor = 0;
  while (cursor < arrayBody.length) {
    const openBrace = arrayBody.indexOf('{', cursor);
    if (openBrace === -1) {
      break;
    }
    const closeBrace = findMatchingBrace(arrayBody, openBrace);
    if (closeBrace === -1) {
      break;
    }
    items.push(arrayBody.slice(openBrace, closeBrace + 1));
    cursor = closeBrace + 1;
  }
  return items;
}

function extractStringProperty(objectSource, propName) {
  const propRegex = new RegExp(`\\b${propName}\\s*:\\s*(['"\`])((?:\\\\.|(?!\\1)[\\s\\S])*)\\1`);
  const match = propRegex.exec(objectSource);
  return match ? match[2] : null;
}

function containsSentinel(text) {
  const lowered = text.toLowerCase();
  return SENTINEL_MARKERS.some((marker) => lowered.includes(marker.toLowerCase()));
}

/**
 * Validates the TypeScript source of `legal-content.ts` against AC-98.
 * @param {string} sourceText
 * @returns {{ ok: boolean; errors: string[] }}
 */
export function verifyLegalContentSource(sourceText) {
  const errors = [];

  const flagMatch =
    /\bexport\s+const\s+LEGAL_CONTENT_IS_PLACEHOLDER(?:\s*:\s*boolean)?\s*=\s*(true|false)\s*;/.exec(
      sourceText,
    );
  if (!flagMatch) {
    errors.push('Could not find exported boolean constant LEGAL_CONTENT_IS_PLACEHOLDER.');
  } else if (flagMatch[1] !== 'false') {
    errors.push('LEGAL_CONTENT_IS_PLACEHOLDER is true — placeholder legal copy is not allowed in production.');
  }

  const legalContentBlock = extractObjectLiteralBlock(
    sourceText,
    /\bexport\s+const\s+LEGAL_CONTENT\b[\s\S]*?=\s*\{/,
  );
  if (!legalContentBlock) {
    errors.push('Could not parse exported LEGAL_CONTENT object.');
    return { ok: false, errors };
  }

  for (const lang of ['he', 'en']) {
    const langBlock = extractObjectLiteralBlock(
      legalContentBlock,
      new RegExp(`\\b${lang}\\s*:\\s*\\{`),
    );
    if (!langBlock) {
      errors.push(`Missing "${lang}" legal document block in LEGAL_CONTENT.`);
      continue;
    }

    if (containsSentinel(langBlock)) {
      errors.push(`Language "${lang}" contains development placeholder sentinel copy.`);
    }

    const title = extractStringProperty(langBlock, 'title');
    const intro = extractStringProperty(langBlock, 'intro');
    if (!title || !title.trim()) {
      errors.push(`Language "${lang}" has an empty or missing document title.`);
    }
    if (!intro || !intro.trim()) {
      errors.push(`Language "${lang}" has an empty or missing document intro.`);
    }

    const sectionBlocks = extractSectionsArray(langBlock);
    if (sectionBlocks.length < EXPECTED_SECTIONS) {
      errors.push(
        `Language "${lang}" defines ${sectionBlocks.length} sections; at least ${EXPECTED_SECTIONS} non-empty sections are required.`,
      );
    }

    let nonEmptyCount = 0;
    sectionBlocks.forEach((sectionBlock, idx) => {
      const secTitle = extractStringProperty(sectionBlock, 'title');
      const secBody = extractStringProperty(sectionBlock, 'body');
      if (!secTitle || !secTitle.trim() || !secBody || !secBody.trim()) {
        errors.push(`Language "${lang}" section #${idx + 1} has an empty title or body.`);
      } else {
        nonEmptyCount += 1;
      }
      if (containsSentinel(sectionBlock)) {
        errors.push(`Language "${lang}" section #${idx + 1} contains placeholder copy.`);
      }
    });

    if (nonEmptyCount < EXPECTED_SECTIONS) {
      errors.push(
        `Language "${lang}" has only ${nonEmptyCount} non-empty sections (required: ${EXPECTED_SECTIONS}).`,
      );
    }
  }

  return { ok: errors.length === 0, errors };
}

function runCli() {
  const currentDir = dirname(fileURLToPath(import.meta.url));
  const targetPath = process.argv[2]
    ? resolve(process.cwd(), process.argv[2])
    : resolve(currentDir, 'legal-content.ts');

  const source = readFileSync(targetPath, 'utf8');
  const result = verifyLegalContentSource(source);

  if (!result.ok) {
    console.error(`[AC-98 FAIL] Production legal content guard failed for ${targetPath}:`);
    for (const err of result.errors) {
      console.error(`  - ${err}`);
    }
    process.exit(1);
  }

  console.log(`[AC-98 PASS] Approved bilingual 9-section legal content verified in ${targetPath}.`);
}

const invokedPath = process.argv[1] ? resolve(process.argv[1]) : null;
const thisFilePath = fileURLToPath(import.meta.url);
if (invokedPath === thisFilePath) {
  runCli();
}
