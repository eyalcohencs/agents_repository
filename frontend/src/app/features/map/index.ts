export {
  DEFAULT_EDGE_HIT_TOLERANCE_PX,
  distanceToEdgeInPixels,
  findNearbyRatableEdges,
  mergeRatableEdges,
  projectLatLngToWorldPixels,
  resolveEdgeClick,
  type EdgeSelectionResolution,
  type NearbyEdgeMatch,
  type RatableEdgeCandidate,
} from './edge-disambiguation';
export { EdgeDisambiguationDialogComponent } from './edge-disambiguation-dialog.component';
export { EdgeRatingDialogComponent } from './edge-rating-dialog.component';
export {
  GPX_11_NAMESPACE,
  GPX_11_SCHEMA_LOCATION,
  GPX_11_XSI_NAMESPACE,
  GPX_DEFAULT_FILENAME,
  buildGpx11Xml,
  downloadRouteGpx,
  escapeXml,
  extractOrderedRoutePoints,
  hasValidRoutePoints,
  type GpxDownloadOptions,
  type GpxExportOptions,
} from './gpx-exporter';
export { registerMapI18nScope } from './map-i18n';
export { MAP_ROUTES } from './map.routes';
export { MAP_SEARCH_DEBOUNCE_MS, MapSearchBarComponent } from './map-search-bar.component';
export {
  RouteRequestService,
  generateRouteRequestId,
  type RouteEndpoints,
  type RouteRequestError,
} from './route-request.service';
export {
  DEFAULT_NETWORK_LAYER_MIN_ZOOM,
  OT_GEOLOCATION,
  TrackMapPageComponent,
  type GeolocationProvider,
} from './track-map-page.component';
