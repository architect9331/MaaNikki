/**
 * Pure helpers for the offline material map.
 *
 * Coordinates in the material catalog are map-image pixels. Points deliberately do not carry a
 * time or an account state: every spawner is a shared candidate location, not a guaranteed pickup.
 */

export type MaterialKind = 'plant' | 'insect' | 'animal' | 'fish';

export const MATERIAL_KIND_ORDER = ['plant', 'insect', 'animal', 'fish'] as const satisfies readonly MaterialKind[];

export const MATERIAL_KIND_COLOR: Record<MaterialKind, string> = {
  plant: '#4ade80',
  insect: '#facc15',
  animal: '#f472b6',
  fish: '#38bdf8',
};

export const MATERIAL_KIND_LABEL: Record<MaterialKind, string> = {
  plant: '植物',
  insect: '昆虫',
  animal: '动物',
  fish: '钓鱼点',
};

export interface MaterialMapInfo {
  id: string;
  title: string;
  width: number;
  height: number;
  image: string;
}

export interface MaterialMapImageSource {
  readonly path: string;
  readonly mime: 'image/webp' | 'image/png';
}

export type MaterialMapImageVariant = 'color' | 'preview';

/** Color artwork is preferred; the old transparent preview stays available as the fallback. */
export interface MaterialMapImages {
  readonly color: MaterialMapImageSource | null;
  readonly fallback: MaterialMapImageSource;
  readonly maxFitFactor: number;
}

export interface MaterialPoint {
  cid: string;
  name: string;
  kind: MaterialKind;
  x: number;
  y: number;
  z: number;
  cond?: string;
}

/** A downscaled alpha mask sampled from the transparent material artwork. */
export interface MaterialMapBoundary {
  readonly width: number;
  readonly height: number;
  /** Row-major one-byte coverage values; 1 means "on the map", 0 means transparent outside it. */
  readonly inside: Uint8Array;
}

/**
 * Downsampling averages the artwork's anti-aliased fringe into the mask. A coverage of at least
 * half keeps the boundary inclusive without letting the faint transparent halo count as terrain.
 */
export const MATERIAL_BOUNDARY_ALPHA_THRESHOLD = 128;

/** Convert RGBA pixels (for example from a downscaled map canvas) into a reusable terrain mask. */
export function buildMaterialMapBoundary(
  rgba: Uint8Array | Uint8ClampedArray,
  width: number,
  height: number,
): MaterialMapBoundary {
  if (!Number.isInteger(width) || !Number.isInteger(height) || width < 1 || height < 1) {
    throw new RangeError('地图轮廓尺寸无效。');
  }
  const pixelCount = width * height;
  if (rgba.length < pixelCount * 4) throw new RangeError('地图轮廓像素数据不完整。');
  const inside = new Uint8Array(pixelCount);
  for (let index = 0; index < pixelCount; index += 1) {
    inside[index] = rgba[index * 4 + 3] >= MATERIAL_BOUNDARY_ALPHA_THRESHOLD ? 1 : 0;
  }
  return { width, height, inside };
}

/**
 * Test a catalog coordinate (map-image pixels) against the artwork mask. The mask is deliberately
 * independent of the viewport: zooming or moving the camera never reveals candidates outside it.
 */
export function isMaterialPointInsideMap(
  point: Pick<MaterialPoint, 'x' | 'y'>,
  map: Pick<MaterialMapInfo, 'width' | 'height'>,
  boundary: MaterialMapBoundary,
): boolean {
  if (point.x < 0 || point.y < 0 || point.x > map.width || point.y > map.height) return false;
  if (map.width <= 0 || map.height <= 0) return false;
  const x = Math.min(boundary.width - 1, Math.floor((point.x / map.width) * boundary.width));
  const y = Math.min(boundary.height - 1, Math.floor((point.y / map.height) * boundary.height));
  return boundary.inside[y * boundary.width + x] === 1;
}

/** Remove catalog candidates outside the rendered terrain while preserving their order. */
export function filterMaterialMapPoints<T extends Pick<MaterialPoint, 'x' | 'y'>>(
  points: readonly T[],
  map: Pick<MaterialMapInfo, 'width' | 'height'>,
  boundary: MaterialMapBoundary,
): T[] {
  return points.filter((point) => isMaterialPointInsideMap(point, map, boundary));
}

export interface MaterialCatalogMeta {
  id: string;
  name: string;
  kind: MaterialKind;
  count: number;
}

export interface MaterialEntry extends MaterialCatalogMeta {
  /** Number of catalog spawners in the currently selected map. */
  mapCount: number;
}

export interface MapViewport {
  width: number;
  height: number;
}

/** The map-space point (cx, cy) shown at the centre of the viewport, in CSS pixels per map unit. */
export interface MapCamera {
  scale: number;
  cx: number;
  cy: number;
}

export interface MaterialCluster<T extends Pick<MaterialPoint, 'x' | 'y' | 'kind'> = MaterialPoint> {
  x: number;
  y: number;
  count: number;
  kinds: Record<MaterialKind, number>;
  representative: T;
  members: T[];
  /** World-space merge radius used to build this cluster; zero for raw (unmerged) layers. */
  worldRadius?: number;
}

export interface ScreenMaterialCluster<T extends Pick<MaterialPoint, 'x' | 'y' | 'kind'> = MaterialPoint> extends MaterialCluster<T> {
  sx: number;
  sy: number;
}

export interface MaterialClusterLayer<T extends Pick<MaterialPoint, 'x' | 'y' | 'kind'> = MaterialPoint> {
  clusters: MaterialCluster<T>[];
  /** World distance represented by the selected screen-space clustering radius. */
  worldRadius: number;
  /** The clustered zoom bucket, used to keep membership stable between wheel ticks. */
  quantizedRelativeZoom: number;
  /** Radius ladder value in CSS pixels at the quantized zoom. */
  radiusPx: number;
  /** Index on that radius ladder. */
  radiusStep: number;
}

const FIT_PADDING = 24;
const MIN_SCALE = 0.0001;
const MAX_CLUSTER_STEPS = 40;

/**
 * Map navigation deliberately treats "the whole map fits" as 1×. Every map has the same hard
 * ceiling of 30×, independent of artwork resolution or viewport size, so the raw-point layer
 * beyond 6× is always reachable and the maximum magnification has one predictable value.
 */
export const MATERIAL_ZOOM = {
  maxFitFactor: 30,
  /** The local detail layer starts here; all five maps can reach it at their maximum zoom. */
  detailFitFactor: 3,
  /** Strictly above this fit-relative zoom, individual point markers replace grouped bubbles. */
  rawPointFitFactor: 6,
  buttonStep: 1.35,
  clusterStep: 1.8,
  wheelSensitivity: 0.0012,
  wheelMaxStep: 1.15,
} as const;

export const SINGLE_POINT_RADIUS = 4;
export const DETAIL_SINGLE_POINT_RADIUS = 2.5;
export const MARKER_BUDGET = 72;
export const MIN_CLUSTER_RADIUS = 34;
export const DETAIL_MIN_MERGE_RADIUS = 12;
const CLUSTER_RADIUS_GROWTH = 1.25;

const clamp = (value: number, min: number, max: number) => Math.max(min, Math.min(max, value));

/**
 * Explicit material-map artwork. Do not infer the color path from the legacy map filename: these
 * are pre-rendered WebP cutouts, not the opaque route-editor artwork. All maps share the same
 * 30× ceiling from MATERIAL_ZOOM.
 */
export const MATERIAL_MAP_SPECS = {
  danqing: {
    color: { path: 'resource/navigation/maps/material_color/danqing.webp', mime: 'image/webp' },
    preview: { path: 'resource/navigation/maps/material_preview/danqing.png', mime: 'image/png' },
    maxFitFactor: MATERIAL_ZOOM.maxFitFactor,
  },
  firework: {
    color: { path: 'resource/navigation/maps/material_color/firework.webp', mime: 'image/webp' },
    preview: { path: 'resource/navigation/maps/material_preview/firework.png', mime: 'image/png' },
    maxFitFactor: MATERIAL_ZOOM.maxFitFactor,
  },
  miraland: {
    color: { path: 'resource/navigation/maps/material_color/miraland.webp', mime: 'image/webp' },
    preview: { path: 'resource/navigation/maps/material_preview/miraland.png', mime: 'image/png' },
    maxFitFactor: MATERIAL_ZOOM.maxFitFactor,
  },
  serenity: {
    color: { path: 'resource/navigation/maps/material_color/serenity.webp', mime: 'image/webp' },
    preview: { path: 'resource/navigation/maps/material_preview/serenity.png', mime: 'image/png' },
    maxFitFactor: MATERIAL_ZOOM.maxFitFactor,
  },
  wanxiang: {
    color: { path: 'resource/navigation/maps/material_color/wanxiang.webp', mime: 'image/webp' },
    preview: { path: 'resource/navigation/maps/material_preview/wanxiang.png', mime: 'image/png' },
    maxFitFactor: MATERIAL_ZOOM.maxFitFactor,
  },
} as const satisfies Record<string, {
  color: MaterialMapImageSource;
  preview: MaterialMapImageSource;
  maxFitFactor: number;
}>;

/** Material art is a transparent cutout; unknown maps keep the route editor's legacy fallback. */
export function resolveMaterialMapImages(
  map: Pick<MaterialMapInfo, 'id' | 'width' | 'image'>,
): MaterialMapImages {
  const spec = MATERIAL_MAP_SPECS[map.id as keyof typeof MATERIAL_MAP_SPECS];
  if (spec) {
    return { color: spec.color, fallback: spec.preview, maxFitFactor: spec.maxFitFactor };
  }
  const relative = map.image.replace(/^\/+/, '');
  const image = map.width > 8192 ? relative.replace(/\.png(?=$|\?)/i, '_bigmap.png') : relative;
  return {
    color: null,
    fallback: { path: `resource/navigation/${image}`, mime: 'image/png' },
    maxFitFactor: MATERIAL_ZOOM.maxFitFactor,
  };
}

function materialFitFactor(mapId: string): number {
  return MATERIAL_MAP_SPECS[mapId as keyof typeof MATERIAL_MAP_SPECS]?.maxFitFactor ?? MATERIAL_ZOOM.maxFitFactor;
}

export function normalizeMaterialQuery(query: string): string {
  return query.trim().toLowerCase();
}

export function matchesMaterialQuery(name: string, id: string, query: string): boolean {
  const needle = normalizeMaterialQuery(query);
  if (!needle) return true;
  const idQuery = needle.startsWith('#') ? needle.slice(1) : needle;
  return name.toLowerCase().includes(needle) || id === idQuery;
}

/**
 * Snap a fit-relative zoom to the nearest lower quarter-octave bucket. The tiny epsilon makes the
 * helper idempotent for already-quantized zoom values: binary floating-point log2 otherwise maps
 * exact boundaries such as 2^(1/4) or 2^(3/4) to the preceding bucket.
 */
export function quantizedMaterialRelativeZoom(relativeZoom: number): number {
  const relative = Number.isFinite(relativeZoom) && relativeZoom > 1 ? relativeZoom : 1;
  return 2 ** (Math.floor(Math.log2(relative) * 4 + 1e-9) / 4);
}

/** Initial whole-map view. A little breathing room keeps the map frame visible. */
export function fitCamera(viewport: MapViewport, map: MaterialMapInfo): MapCamera {
  const scale = Math.min(
    Math.max(1, viewport.width - FIT_PADDING * 2) / map.width,
    Math.max(1, viewport.height - FIT_PADDING * 2) / map.height,
  );
  return { scale: Math.max(MIN_SCALE, scale), cx: map.width / 2, cy: map.height / 2 };
}

/**
 * Keep the whole-map view as the unit. Detail is capped at a fixed 30× fit-relative magnification
 * for every map, viewport and image variant. The raw-point layer beyond 6× must stay reachable even
 * with lower-resolution fallback art or a very large viewport, so image density no longer lowers
 * the ceiling. Inputs are clamped to at least the whole-map view (1×).
 */
export function maxScaleFor(viewport: MapViewport, map: MaterialMapInfo): number {
  const fit = fitCamera(viewport, map).scale;
  const factor = materialFitFactor(map.id);
  return Math.max(fit, fit * factor);
}

/** Resize in fit-relative units so window changes cannot silently switch point layers. */
export function resizeMaterialCamera(
  camera: MapCamera, previousViewport: MapViewport, viewport: MapViewport, map: MaterialMapInfo,
): MapCamera {
  const zoom = camera.scale / fitCamera(previousViewport, map).scale;
  return clampCamera({ ...camera, scale: zoom * fitCamera(viewport, map).scale }, viewport, map);
}

/** Convert a wheel delta into one bounded zoom step (trackpad deltas stay smooth). */
export function wheelZoomFactor(deltaY: number): number {
  if (!Number.isFinite(deltaY) || deltaY === 0) return 1;
  const raw = Math.exp(-deltaY * MATERIAL_ZOOM.wheelSensitivity);
  return clamp(raw, 1 / MATERIAL_ZOOM.wheelMaxStep, MATERIAL_ZOOM.wheelMaxStep);
}

/**
 * Keep the camera on the map. Once the viewport is larger than the map at the current scale, the
 * corresponding axis stays centered instead of exposing empty space around the map.
 */
export function clampCamera(
  camera: MapCamera,
  viewport: MapViewport,
  map: MaterialMapInfo,
  maxScale = maxScaleFor(viewport, map),
): MapCamera {
  const minScale = fitCamera(viewport, map).scale;
  const upper = Math.max(minScale, maxScale);
  const scale = clamp(camera.scale, minScale, upper);
  const halfWidth = viewport.width / (2 * scale);
  const halfHeight = viewport.height / (2 * scale);
  const cx = halfWidth >= map.width / 2
    ? map.width / 2
    : clamp(camera.cx, halfWidth, map.width - halfWidth);
  const cy = halfHeight >= map.height / 2
    ? map.height / 2
    : clamp(camera.cy, halfHeight, map.height - halfHeight);
  return { scale, cx, cy };
}

/** Zoom around a screen anchor, keeping the map point under that anchor fixed. */
export function zoomCameraAt(
  camera: MapCamera,
  anchor: { x: number; y: number },
  factor: number,
  viewport: MapViewport,
  map: MaterialMapInfo,
  maxScale = maxScaleFor(viewport, map),
): MapCamera {
  const fit = fitCamera(viewport, map).scale;
  const nextScale = clamp(camera.scale * factor, fit, Math.max(fit, maxScale));
  const offsetX = anchor.x - viewport.width / 2;
  const offsetY = anchor.y - viewport.height / 2;
  const worldX = camera.cx + offsetX / camera.scale;
  const worldY = camera.cy + offsetY / camera.scale;
  return clampCamera(
    { scale: nextScale, cx: worldX - offsetX / nextScale, cy: worldY - offsetY / nextScale },
    viewport,
    map,
    maxScale,
  );
}

/** Pan by screen pixels (positive dx moves the content to the right). */
export function panCameraBy(
  camera: MapCamera,
  dx: number,
  dy: number,
  viewport: MapViewport,
  map: MaterialMapInfo,
  maxScale = maxScaleFor(viewport, map),
): MapCamera {
  return clampCamera(
    { scale: camera.scale, cx: camera.cx - dx / camera.scale, cy: camera.cy - dy / camera.scale },
    viewport,
    map,
    maxScale,
  );
}

export type MaterialKeyboardPanKey = 'ArrowLeft' | 'ArrowRight' | 'ArrowUp' | 'ArrowDown';

/**
 * Move the viewport (not just the content) in the arrow's direction by about a tenth of its
 * shorter side. One keyboard step is large enough to reach new markers without overshooting them.
 */
export function panCameraByArrowKey(
  camera: MapCamera,
  key: MaterialKeyboardPanKey,
  viewport: MapViewport,
  map: MaterialMapInfo,
  maxScale = maxScaleFor(viewport, map),
): MapCamera {
  const step = Math.max(24, Math.round(Math.min(viewport.width, viewport.height) * 0.1));
  const dx = key === 'ArrowRight' ? -step : key === 'ArrowLeft' ? step : 0;
  const dy = key === 'ArrowDown' ? -step : key === 'ArrowUp' ? step : 0;
  return panCameraBy(camera, dx, dy, viewport, map, maxScale);
}

/**
 * Jump to one candidate at the full allowed detail scale. This is only a point-local zoom: it
 * never reframes a whole material, and the user remains free to pan away or zoom back out.
 */
export function detailCameraForPoint(
  point: Pick<MaterialPoint, 'x' | 'y'>,
  viewport: MapViewport,
  map: MaterialMapInfo,
): MapCamera {
  const maxScale = maxScaleFor(viewport, map);
  return clampCamera({ scale: maxScale, cx: point.x, cy: point.y }, viewport, map, maxScale);
}

/**
 * Greedy, world-anchored clustering. Seeds stay at least `worldRadius` apart, every member is
 * attached to its nearest eligible seed, and each point appears in exactly one cluster. Because
 * the threshold is measured in world units, panning cannot reshuffle the clusters.
 */
function clusterByWorldRadius<T extends Pick<MaterialPoint, 'x' | 'y' | 'kind'>>(
  points: readonly T[],
  worldRadius: number,
): MaterialCluster<T>[] {
  const radius = Number.isFinite(worldRadius) && worldRadius > 0 ? worldRadius : MIN_CLUSTER_RADIUS;
  const radiusSquared = radius * radius;
  const seeds: MaterialCluster<T>[] = [];
  const grid = new Map<number, number[]>();
  const keyOf = (gx: number, gy: number) => (gx + 1) * 1_000_000 + (gy + 1);

  for (const point of points) {
    if (!Number.isFinite(point.x) || !Number.isFinite(point.y)) continue;
    const gx = Math.floor(point.x / radius);
    const gy = Math.floor(point.y / radius);
    let nearest = -1;
    let nearestDistance = radiusSquared;
    for (let dx = -1; dx <= 1; dx += 1) {
      for (let dy = -1; dy <= 1; dy += 1) {
        const bucket = grid.get(keyOf(gx + dx, gy + dy));
        if (!bucket) continue;
        for (const index of bucket) {
          const seed = seeds[index];
          const ddx = seed.x - point.x;
          const ddy = seed.y - point.y;
          const distance = ddx * ddx + ddy * ddy;
          if (distance <= nearestDistance) {
            nearest = index;
            nearestDistance = distance;
          }
        }
      }
    }
    if (nearest >= 0) {
      const cluster = seeds[nearest];
      cluster.count += 1;
      cluster.kinds[point.kind] += 1;
      cluster.members.push(point);
      continue;
    }
    const kinds: Record<MaterialKind, number> = { plant: 0, insect: 0, animal: 0, fish: 0 };
    kinds[point.kind] += 1;
    seeds.push({
      x: point.x,
      y: point.y,
      count: 1,
      kinds,
      representative: point,
      members: [point],
      worldRadius: radius,
    });
    const key = keyOf(gx, gy);
    const bucket = grid.get(key);
    if (bucket) bucket.push(seeds.length - 1);
    else grid.set(key, [seeds.length - 1]);
  }
  return seeds;
}

function projectClusters<T extends Pick<MaterialPoint, 'x' | 'y' | 'kind'>>(
  clusters: readonly MaterialCluster<T>[],
  camera: MapCamera,
  viewport: MapViewport,
): ScreenMaterialCluster<T>[] {
  return clusters.map((cluster) => ({
    ...cluster,
    sx: viewport.width / 2 + (cluster.x - camera.cx) * camera.scale,
    sy: viewport.height / 2 + (cluster.y - camera.cy) * camera.scale,
  }));
}

/**
 * Group raw points with a screen-space merge radius. A single-point result is kept only when it
 * is genuinely isolated from every other seed by that radius.
 */
export function clusterMaterialPoints<T extends Pick<MaterialPoint, 'x' | 'y' | 'kind'>>(
  points: readonly T[],
  camera: MapCamera,
  viewport: MapViewport,
  radiusPx = MIN_CLUSTER_RADIUS,
): ScreenMaterialCluster<T>[] {
  if (!Number.isFinite(camera.scale) || camera.scale <= 0) return [];
  const worldRadius = Math.max(0.0001, radiusPx / camera.scale);
  return projectClusters(clusterByWorldRadius(points, worldRadius), camera, viewport);
}

/**
 * Build the visible-overview layer used by the canvas. The chosen world radius depends only on
 * points, fit scale and a quantized zoom bucket (never on the pan position), which keeps cluster
 * membership and bubble positions stable during dragging. Increasing the radius until the global
 * cluster count fits the viewport-proportional budget gives a bounded marker count at every zoom.
 */
export function buildMaterialClusterLayer<T extends Pick<MaterialPoint, 'x' | 'y' | 'kind'>>(
  points: readonly T[],
  scale: number,
  fitScale: number,
  budget = MARKER_BUDGET,
): MaterialClusterLayer<T> {
  const relative = fitScale > 0 && Number.isFinite(scale) ? Math.max(1, scale / fitScale) : 1;
  const quantizedRelativeZoom = quantizedMaterialRelativeZoom(relative);
  const quantizedScale = fitScale * quantizedRelativeZoom;
  const globalBudget = Math.max(1, Math.ceil(budget * quantizedRelativeZoom * quantizedRelativeZoom));
  let radiusPx = MIN_CLUSTER_RADIUS;
  let worldRadius = radiusPx / Math.max(MIN_SCALE, quantizedScale);
  let clusters = clusterByWorldRadius(points, worldRadius);
  let radiusStep = 0;
  while (clusters.length > globalBudget && radiusStep < MAX_CLUSTER_STEPS) {
    radiusPx *= CLUSTER_RADIUS_GROWTH;
    worldRadius = radiusPx / Math.max(MIN_SCALE, quantizedScale);
    clusters = clusterByWorldRadius(points, worldRadius);
    radiusStep += 1;
  }
  return { clusters, worldRadius, quantizedRelativeZoom, radiusPx, radiusStep };
}

export type MaterialDetailLayer<T extends Pick<MaterialPoint, 'x' | 'y' | 'kind'>> = Omit<MaterialClusterLayer<T>, 'radiusStep'>;

/**
 * Screen-space merge radius used by the detail layer. The radius only depends on the quantized
 * relative zoom (never on pan), shrinks from the overview radius as the user zooms in, and stops
 * at a compact minimum so very close candidates still show their multiplicity.
 */
export function detailMergeRadiusPx(relativeZoom: number): number {
  const relative = Number.isFinite(relativeZoom) && relativeZoom > 1 ? relativeZoom : 1;
  return Math.max(DETAIL_MIN_MERGE_RADIUS, MIN_CLUSTER_RADIUS / Math.sqrt(relative));
}

export function isMaterialDetailZoom(scale: number, fitScale: number): boolean {
  if (!Number.isFinite(scale) || !Number.isFinite(fitScale) || fitScale <= 0) return false;
  return scale / fitScale >= MATERIAL_ZOOM.detailFitFactor - 1e-9;
}

/** Beyond 6× fit, stop merging nearby candidates and draw the raw-point layer instead. */
export function isMaterialRawPointZoom(scale: number, fitScale: number): boolean {
  if (!Number.isFinite(scale) || !Number.isFinite(fitScale) || fitScale <= 0) return false;
  return scale / fitScale > MATERIAL_ZOOM.rawPointFitFactor + 1e-9;
}

/**
 * Local detail layer for high zoom. Unlike the overview's 72-marker budget it has no viewport
 * growth loop: only points within the smaller detail radius merge, and the Canvas projects just
 * the visible subset. Membership still uses the same quantized, world-anchored clustering as the
 * overview, so dragging cannot reshuffle candidates.
 */
export function buildMaterialDetailLayer<T extends Pick<MaterialPoint, 'x' | 'y' | 'kind'>>(
  points: readonly T[],
  scale: number,
  fitScale: number,
): MaterialDetailLayer<T> {
  const relative = fitScale > 0 && Number.isFinite(scale) ? Math.max(1, scale / fitScale) : 1;
  const quantizedRelativeZoom = quantizedMaterialRelativeZoom(relative);
  const quantizedScale = fitScale * quantizedRelativeZoom;
  const radiusPx = detailMergeRadiusPx(quantizedRelativeZoom);
  const worldRadius = radiusPx / Math.max(MIN_SCALE, quantizedScale);
  return {
    clusters: clusterByWorldRadius(points, worldRadius),
    worldRadius,
    quantizedRelativeZoom,
    radiusPx,
  };
}

/**
 * Raw-point layer above 6×. There is no proximity merge, so every distinct location in the
 * viewport becomes a single dot. Exact coordinate collisions share that dot and keep their member
 * list so the Canvas can open all co-located candidates together.
 */
export function buildRawMaterialDetailLayer<T extends Pick<MaterialPoint, 'x' | 'y' | 'kind'>>(
  points: readonly T[],
  scale: number,
  fitScale: number,
): MaterialDetailLayer<T> {
  const clusters: MaterialCluster<T>[] = [];
  const byLocation = new Map<string, MaterialCluster<T>>();
  for (const point of points) {
    if (!Number.isFinite(point.x) || !Number.isFinite(point.y)) continue;
    const key = `${point.x}\u0000${point.y}`;
    const existing = byLocation.get(key);
    if (existing) {
      existing.count += 1;
      existing.kinds[point.kind] += 1;
      existing.members.push(point);
      continue;
    }
    const kinds: Record<MaterialKind, number> = { plant: 0, insect: 0, animal: 0, fish: 0 };
    kinds[point.kind] += 1;
    const cluster: MaterialCluster<T> = {
      x: point.x,
      y: point.y,
      count: 1,
      kinds,
      representative: point,
      members: [point],
    };
    clusters.push(cluster);
    byLocation.set(key, cluster);
  }
  return {
    clusters,
    worldRadius: 0,
    quantizedRelativeZoom: quantizedMaterialRelativeZoom(fitScale > 0 && Number.isFinite(scale) ? scale / fitScale : 1),
    radiusPx: 0,
  };
}

/**
 * Move one rung up the radius ladder. The canvas keeps the previous rung while panning, so a
 * dense neighbourhood may trigger more aggregation but never causes continuous reshuffling.
 */
export function growMaterialClusterLayer<T extends Pick<MaterialPoint, 'x' | 'y' | 'kind'>>(
  points: readonly T[],
  layer: MaterialClusterLayer<T>,
  fitScale: number,
): MaterialClusterLayer<T> {
  const radiusStep = Math.min(MAX_CLUSTER_STEPS, layer.radiusStep + 1);
  const radiusPx = MIN_CLUSTER_RADIUS * CLUSTER_RADIUS_GROWTH ** radiusStep;
  const worldRadius = radiusPx / Math.max(MIN_SCALE, fitScale * layer.quantizedRelativeZoom);
  return {
    clusters: clusterByWorldRadius(points, worldRadius),
    worldRadius,
    quantizedRelativeZoom: layer.quantizedRelativeZoom,
    radiusPx,
    radiusStep,
  };
}

/** The three marker styles drawn by the canvas: overview bubbles, detail bubbles and raw points. */
export type MaterialMarkerMode = 'overview' | 'detail' | 'raw';

/**
 * Clusters whose painted marker bounds intersect the viewport. A marker only counts as visible when
 * its full painted footprint (including the outline and aggregate halo) touches the viewport; the
 * larger pointer hit areas are deliberately excluded from culling. When an aggregate bubble is
 * completely off-screen but some of its members are inside, only those boundary members are split
 * into local aggregates with the same world radius. This keeps an off-screen seed from hiding the
 * points it represents, even within a few pixels of the viewport edge.
 */
export function visibleMaterialClusters<T extends Pick<MaterialPoint, 'x' | 'y' | 'kind'>>(
  clusters: readonly MaterialCluster<T>[],
  camera: MapCamera,
  viewport: MapViewport,
  mode: MaterialMarkerMode = 'overview',
): ScreenMaterialCluster<T>[] {
  const visible: ScreenMaterialCluster<T>[] = [];
  for (const cluster of clusters) {
    const sx = viewport.width / 2 + (cluster.x - camera.cx) * camera.scale;
    const sy = viewport.height / 2 + (cluster.y - camera.cy) * camera.scale;
    const outerRadius = materialMarkerOuterRadius(cluster, mode);
    if (
      sx >= -outerRadius
      && sy >= -outerRadius
      && sx <= viewport.width + outerRadius
      && sy <= viewport.height + outerRadius
    ) {
      visible.push({ ...cluster, sx, sy });
      continue;
    }

    const inViewport = cluster.members.filter((member) => {
      const memberX = viewport.width / 2 + (member.x - camera.cx) * camera.scale;
      const memberY = viewport.height / 2 + (member.y - camera.cy) * camera.scale;
      return memberX >= 0 && memberX <= viewport.width && memberY >= 0 && memberY <= viewport.height;
    });
    if (inViewport.length === 0) continue;

    const worldRadius = cluster.worldRadius;
    if (worldRadius !== undefined && Number.isFinite(worldRadius) && worldRadius > 0) {
      visible.push(...projectClusters(clusterByWorldRadius(inViewport, worldRadius), camera, viewport));
      continue;
    }
    // A raw/legacy group has no visual merging radius to reuse. Cover its in-view members
    // individually instead of discarding them with the off-screen anchor.
    for (const member of inViewport) {
      const kinds: Record<MaterialKind, number> = { plant: 0, insect: 0, animal: 0, fish: 0 };
      kinds[member.kind] += 1;
      visible.push(...projectClusters([{
        x: member.x,
        y: member.y,
        count: 1,
        kinds,
        representative: member,
        members: [member],
        worldRadius: 0,
      }], camera, viewport));
    }
  }
  return visible;
}

/** Outer painted radius of a marker in CSS pixels, including its halo and centred outline. */
export function materialMarkerOuterRadius(
  cluster: Pick<MaterialCluster, 'count'>,
  mode: MaterialMarkerMode,
): number {
  if (mode === 'raw' || cluster.count === 1) {
    const radius = mode === 'overview'
      ? SINGLE_POINT_RADIUS
      : DETAIL_SINGLE_POINT_RADIUS + (mode === 'raw' && cluster.count > 1 ? 1 : 0);
    return radius + (mode === 'overview' ? 1.35 : 1.15) / 2;
  }
  return mode === 'overview'
    ? clusterRadius(cluster.count) + 1.35
    : detailClusterRadius(cluster.count) + 1;
}

/** Candidate points whose marker centres project inside the viewport, including its edges. */
export function visibleMaterialPoints<T extends Pick<MaterialPoint, 'x' | 'y'>>(
  points: readonly T[],
  camera: MapCamera,
  viewport: MapViewport,
): T[] {
  if (!Number.isFinite(camera.scale) || camera.scale <= 0 || viewport.width <= 0 || viewport.height <= 0) return [];
  const halfWidth = viewport.width / 2;
  const halfHeight = viewport.height / 2;
  const epsilon = 1e-6;
  return points.filter((point) => {
    if (!Number.isFinite(point.x) || !Number.isFinite(point.y)) return false;
    const x = halfWidth + (point.x - camera.cx) * camera.scale;
    const y = halfHeight + (point.y - camera.cy) * camera.scale;
    return x >= -epsilon && x <= viewport.width + epsilon && y >= -epsilon && y <= viewport.height + epsilon;
  });
}

/**
 * Pure convenience helper: start from the overview-proportional cluster layer and tighten its
 * merge radius in the current viewport until the visible marker count respects the normal budget.
 */
export function fitMaterialClusterLayerToViewport<T extends Pick<MaterialPoint, 'x' | 'y' | 'kind'>>(
  points: readonly T[],
  camera: MapCamera,
  viewport: MapViewport,
  fitScale: number,
  budget = MARKER_BUDGET,
): MaterialClusterLayer<T> {
  let layer = buildMaterialClusterLayer(points, camera.scale, fitScale, budget);
  let visible = visibleMaterialClusters(layer.clusters, camera, viewport, 'overview').length;
  while (visible > budget && layer.radiusStep < MAX_CLUSTER_STEPS) {
    layer = growMaterialClusterLayer(points, layer, fitScale);
    visible = visibleMaterialClusters(layer.clusters, camera, viewport, 'overview').length;
  }
  return layer;
}

/**
 * Radius of a numbered aggregate bubble. Individual points use SINGLE_POINT_RADIUS; the largest
 * bubbles stay compact so a seed spacing of MIN_CLUSTER_RADIUS leaves a visible gap.
 */
export function clusterRadius(count: number): number {
  return Math.min(15.5, Math.max(10, 9 + Math.log10(Math.max(2, count)) * 2.1));
}

/** Compact numbered badge in the detail layer; single points use DETAIL_SINGLE_POINT_RADIUS. */
export function detailClusterRadius(count: number): number {
  return Math.max(8, clusterRadius(count) * 0.8);
}

/** Short labels inside cluster bubbles; tooltips always show the exact localized count. */
export function formatCompactCount(count: number): string {
  if (count < 1000) return String(count);
  if (count < 10000) return `${(Math.floor(count / 100) / 10).toFixed(1).replace(/\.0$/, '')}k`;
  return `${Math.round(count / 1000)}k`;
}

/** Nearest individual marker to the cursor, used to resolve a pointer hit at full detail. */
export function nearestMaterialPoint<T extends Pick<MaterialPoint, 'x' | 'y'>>(
  points: readonly T[],
  camera: MapCamera,
  viewport: MapViewport,
  screenX: number,
  screenY: number,
  maxDistance = 12,
): T | null {
  let nearest: T | null = null;
  let bestSquared = maxDistance * maxDistance;
  for (const point of points) {
    const dx = viewport.width / 2 + (point.x - camera.cx) * camera.scale - screenX;
    const dy = viewport.height / 2 + (point.y - camera.cy) * camera.scale - screenY;
    const squared = dx * dx + dy * dy;
    if (squared <= bestSquared) {
      bestSquared = squared;
      nearest = point;
    }
  }
  return nearest;
}
