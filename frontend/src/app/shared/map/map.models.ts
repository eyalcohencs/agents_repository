import { InjectionToken } from '@angular/core';
import type { CoordinateSchema, DifficultyLevel } from '../../api-client';
import type { ExternalConnectorStyle } from '../contracts';

export const ISRAEL_HIKING_TILE_URL =
  'https://israelhiking.osm.org.il/Hebrew/Tiles/{z}/{x}/{y}.png';

export interface OtMapBounds {
  readonly south: number;
  readonly west: number;
  readonly north: number;
  readonly east: number;
}

export interface OtMapViewport {
  readonly center: CoordinateSchema;
  readonly zoom: number;
  readonly bounds: OtMapBounds;
}

export type OtMapMarkerKind = 'start' | 'finish' | 'search' | 'node' | 'custom';

export interface OtMapMarker {
  readonly id: string;
  readonly position: CoordinateSchema;
  readonly kind: OtMapMarkerKind;
  readonly label?: string;
}

export interface OtMapPolyline {
  readonly id: string;
  readonly points: readonly CoordinateSchema[];
  readonly source: 'network' | 'external';
  readonly displayLevel?: DifficultyLevel;
  readonly color?: string;
  readonly weight?: number;
  readonly opacity?: number;
  readonly dashArray?: string;
}

export interface OtMapEdge {
  readonly edgeId: number;
  readonly points: readonly CoordinateSchema[];
  readonly displayLevel: DifficultyLevel;
  readonly avgDifficulty?: number;
  readonly reportCount?: number;
  readonly selected?: boolean;
}

export interface OtMapEdgeClickEvent {
  readonly edge: OtMapEdge;
  readonly position: CoordinateSchema;
}

export interface OtMapRenderPolyline {
  readonly id: string;
  readonly points: readonly CoordinateSchema[];
  readonly color: string;
  readonly weight: number;
  readonly opacity: number;
  readonly dashArray?: string;
  readonly edgeId?: number;
  readonly selected?: boolean;
}

export interface OtMapInitOptions {
  readonly center: CoordinateSchema;
  readonly zoom: number;
  readonly minZoom: number;
  readonly maxZoom: number;
  readonly tileUrl: string;
  readonly preferCanvas: boolean;
  readonly externalConnectorStyle: ExternalConnectorStyle;
}

export interface OtMapAdapterCallbacks {
  readonly onViewportChange: (viewport: OtMapViewport) => void;
  readonly onMapClick: (position: CoordinateSchema) => void;
  readonly onEdgeClick: (edgeId: number, position: CoordinateSchema) => void;
}

export interface OtMapAdapter {
  readonly engine: 'leaflet' | 'headless';
  readonly preferCanvas: boolean;
  readonly tileUrl: string;
  setView(center: CoordinateSchema, zoom?: number): void;
  setZoom(zoom: number): void;
  fitBounds(bounds: OtMapBounds): void;
  getViewport(): OtMapViewport;
  setMarkers(markers: readonly OtMapMarker[]): void;
  setPolylines(polylines: readonly OtMapRenderPolyline[]): void;
  invalidateSize(): void;
  destroy(): void;
}

export type OtMapAdapterFactory = (
  container: HTMLElement,
  options: OtMapInitOptions,
  callbacks: OtMapAdapterCallbacks,
) => OtMapAdapter;

export const OT_LEAFLET_FACTORY = new InjectionToken<OtMapAdapterFactory>('OT_LEAFLET_FACTORY');
