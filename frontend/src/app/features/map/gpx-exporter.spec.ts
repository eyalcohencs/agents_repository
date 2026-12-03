import { describe, expect, it, vi } from 'vitest';
import type { RouteSegmentSchema } from '../../api-client';
import {
  GPX_11_NAMESPACE,
  GPX_11_SCHEMA_LOCATION,
  GPX_DEFAULT_FILENAME,
  buildGpx11Xml,
  downloadRouteGpx,
  escapeXml,
  extractOrderedRoutePoints,
  hasValidRoutePoints,
} from './gpx-exporter';

describe('GPX 1.1 Exporter (AC-35, AC-36, AC-37)', () => {
  const mixedElevationSegments: readonly RouteSegmentSchema[] = [
    {
      source: 'external',
      provider_profile: 'driving-car',
      points: [
        { lat: 32.731, lng: 35.018, ele: 310.5 },
        { lat: 32.725, lng: 35.024, ele: null },
      ],
    },
    {
      source: 'network',
      edge_id: 42,
      display_level: 2,
      avg_difficulty: 2.25,
      points: [
        { lat: 32.725, lng: 35.024, ele: 295 },
        { lat: 32.695, lng: 35.051 },
        { lat: 32.685, lng: 35.062, ele: Number.NaN },
        { lat: 32.675, lng: 35.072, ele: Number.POSITIVE_INFINITY },
      ],
    },
  ];

  it('builds valid GPX 1.1 XML with namespace, schemaLocation, OnTrack metadata, single trk/trkseg, and finite unquoted <ele> only', () => {
    const xml = buildGpx11Xml(mixedElevationSegments, {
      name: 'Carmel <North> & "South" \'Trail\'',
      description: 'Trail & Ridge > 300m',
      generatedAt: '2026-12-01T08:30:00.000Z',
    });

    expect(xml.startsWith('<?xml version="1.0" encoding="UTF-8"?>')).toBe(true);
    expect(xml).toContain(`version="1.1"`);
    expect(xml).toContain(`creator="OnTrack"`);
    expect(xml).toContain(`xmlns="${GPX_11_NAMESPACE}"`);
    expect(xml).toContain(`xsi:schemaLocation="${GPX_11_SCHEMA_LOCATION}"`);

    // Escaped metadata
    expect(xml).toContain('<name>Carmel &lt;North&gt; &amp; &quot;South&quot; &apos;Trail&apos;</name>');
    expect(xml).toContain('<desc>Trail &amp; Ridge &gt; 300m</desc>');
    expect(xml).toContain('<author>\n      <name>OnTrack</name>\n    </author>');
    expect(xml).toContain('<time>2026-12-01T08:30:00.000Z</time>');

    // Single <trk> and single <trkseg>
    expect(xml.match(/<trk>/g)).toHaveLength(1);
    expect(xml.match(/<trkseg>/g)).toHaveLength(1);

    // Parse with DOMParser to verify well-formed XML and exact child structure
    const parsed = new DOMParser().parseFromString(xml, 'application/xml');
    expect(parsed.querySelector('parsererror')).toBeNull();

    const gpxEl = parsed.documentElement;
    expect(gpxEl.tagName).toBe('gpx');
    expect(gpxEl.getAttribute('version')).toBe('1.1');
    expect(gpxEl.getAttribute('xmlns')).toBe(GPX_11_NAMESPACE);

    const trkpts = Array.from(parsed.getElementsByTagName('trkpt'));
    // 6 raw points minus 1 deduplicated segment seam junction = 5 ordered points
    expect(trkpts).toHaveLength(5);

    expect(trkpts[0].getAttribute('lat')).toBe('32.731');
    expect(trkpts[0].getAttribute('lon')).toBe('35.018');
    expect(trkpts[0].getElementsByTagName('ele')[0]?.textContent).toBe('310.5');

    // Seam junction preferred the finite elevation 295 over null
    expect(trkpts[1].getAttribute('lat')).toBe('32.725');
    expect(trkpts[1].getAttribute('lon')).toBe('35.024');
    expect(trkpts[1].getElementsByTagName('ele')[0]?.textContent).toBe('295');

    // Points with undefined, NaN, and Infinity elevation omit <ele> completely
    expect(trkpts[2].getElementsByTagName('ele')).toHaveLength(0);
    expect(trkpts[3].getElementsByTagName('ele')).toHaveLength(0);
    expect(trkpts[4].getElementsByTagName('ele')).toHaveLength(0);
  });

  it('rejects routes with fewer than 2 valid points or invalid coordinates', () => {
    expect(hasValidRoutePoints([])).toBe(false);
    expect(hasValidRoutePoints([{ source: 'network', points: [{ lat: 32.6, lng: 35.0 }] }])).toBe(
      false,
    );
    expect(hasValidRoutePoints(mixedElevationSegments)).toBe(true);

    expect(() => buildGpx11Xml([])).toThrow(/at least 2 valid route points/i);
    expect(() =>
      extractOrderedRoutePoints([
        {
          source: 'network',
          points: [
            { lat: 120, lng: 35 },
            { lat: 32.6, lng: 35.1 },
          ],
        },
      ]),
    ).toThrow(/Invalid GPX coordinate/i);
  });

  it('escapes all five XML special characters and strips XML 1.0 illegal control characters safely', () => {
    expect(escapeXml(`A & B < C > "D" 'E'`)).toBe('A &amp; B &lt; C &gt; &quot;D&quot; &apos;E&apos;');
    expect(escapeXml(`Clean\u0000\u0008\u000B\u000C\u001F\t\n\rText`)).toBe('Clean\t\n\rText');
  });

  it('triggers a client-side route.gpx download with zero HTTP requests', () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch');
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    const createObjectUrlSpy = vi.fn().mockReturnValue('blob:mock-gpx');
    const revokeObjectUrlSpy = vi.fn();
    URL.createObjectURL = createObjectUrlSpy;
    URL.revokeObjectURL = revokeObjectUrlSpy;

    let capturedDownload = '';
    let capturedHref = '';
    let clicked = false;

    const origCreateElement = document.createElement.bind(document);
    const createElementSpy = vi.spyOn(document, 'createElement').mockImplementation((tagName: string) => {
      const el = origCreateElement(tagName);
      if (tagName === 'a') {
        vi.spyOn(el as HTMLAnchorElement, 'click').mockImplementation(() => {
          clicked = true;
          capturedDownload = (el as HTMLAnchorElement).download;
          capturedHref = (el as HTMLAnchorElement).href;
        });
      }
      return el;
    });

    try {
      const xml = downloadRouteGpx(mixedElevationSegments);

      expect(xml).toContain('<gpx ');
      expect(createObjectUrlSpy).toHaveBeenCalledOnce();
      expect(clicked).toBe(true);
      expect(capturedDownload).toBe(GPX_DEFAULT_FILENAME);
      expect(capturedHref).toBe('blob:mock-gpx');
      expect(revokeObjectUrlSpy).toHaveBeenCalledWith('blob:mock-gpx');
      expect(fetchSpy).not.toHaveBeenCalled();
    } finally {
      createElementSpy.mockRestore();
      URL.createObjectURL = origCreate;
      URL.revokeObjectURL = origRevoke;
      fetchSpy.mockRestore();
    }
  });
});
