export function extractSameOriginApiPath(
  url: string,
  doc: Document | null | undefined,
): string | null {
  const trimmed = url.trim();
  if (!trimmed || trimmed.startsWith('//')) {
    return null;
  }

  if (trimmed.startsWith('/')) {
    const endIndex = trimmed.search(/[?#]/);
    const pathname = endIndex === -1 ? trimmed : trimmed.slice(0, endIndex);
    return pathname.startsWith('/api/') ? pathname : null;
  }

  try {
    const parsed = new URL(trimmed);
    const origin = doc?.defaultView?.location?.origin;
    if (!origin || origin === 'null') {
      return null;
    }
    if (parsed.origin !== origin) {
      return null;
    }
    return parsed.pathname.startsWith('/api/') ? parsed.pathname : null;
  } catch {
    return null;
  }
}

export function isSameOriginApiRequest(
  url: string,
  doc: Document | null | undefined,
): boolean {
  return extractSameOriginApiPath(url, doc) !== null;
}
