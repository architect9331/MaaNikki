import {
  forwardRef, useCallback, useEffect, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from 'react';
import { AlertTriangle, Loader2, Maximize2, Minus, Plus, RefreshCw } from 'lucide-react';
import clsx from 'clsx';
import {
  DETAIL_SINGLE_POINT_RADIUS, MARKER_BUDGET, MATERIAL_KIND_COLOR, MATERIAL_KIND_LABEL,
  MATERIAL_KIND_ORDER, MATERIAL_ZOOM, SINGLE_POINT_RADIUS, buildMaterialClusterLayer,
  buildMaterialDetailLayer, buildRawMaterialDetailLayer, clampCamera, clusterRadius,
  detailCameraForPoint, detailClusterRadius, fitCamera, formatCompactCount,
  growMaterialClusterLayer, isMaterialDetailZoom, isMaterialRawPointZoom, maxScaleFor, panCameraBy,
  panCameraByArrowKey,
  quantizedMaterialRelativeZoom, resizeMaterialCamera, visibleMaterialClusters, visibleMaterialPoints, wheelZoomFactor, zoomCameraAt,
  type MapCamera, type MapViewport, type MaterialCluster, type MaterialClusterLayer,
  type MaterialDetailLayer, type MaterialKind, type MaterialMapImageVariant, type MaterialMapInfo,
  type MaterialPoint, type ScreenMaterialCluster,
} from './materialMap';

export interface MaterialMapCanvasHandle {
  zoomToPoint: (point: MaterialPoint) => void;
  resetView: () => void;
}

interface Props {
  map: MaterialMapInfo;
  /** A decoded overview image. Coordinates always stay in the map's logical 1× coordinate space. */
  image: HTMLImageElement | null;
  /** Terrain color maps bypass the legacy CSS filter; standard monochrome maps keep it. */
  imageVariant: MaterialMapImageVariant;
  imageLoading: boolean;
  imageError: string | null;
  onRetryImage: () => void;
  /** All candidate markers to show: the filtered points, or the union selected in the sidebar. */
  points: readonly MaterialPoint[];
  selectedPoint: MaterialPoint | null;
  onSelectPoint: (point: MaterialPoint | null) => void;
  /** A bubble at the zoom limit opens a grouped point picker instead of choosing arbitrarily. */
  onInspectCluster: (points: readonly MaterialPoint[] | null) => void;
  /** Candidates whose marker centres are inside the current viewport, for the visible-point list. */
  onVisiblePointsChange: (points: readonly MaterialPoint[]) => void;
}

interface HoverCard {
  key: string;
  x: number;
  y: number;
  title: string;
  lines: string[];
}

interface MarkerHit {
  x: number;
  y: number;
  r: number;
  cluster: MaterialCluster<MaterialPoint>;
}

interface ClusterCache {
  base: MaterialClusterLayer<MaterialPoint>;
  active: MaterialClusterLayer<MaterialPoint>;
}

const EMPTY_VIEWPORT: MapViewport = { width: 0, height: 0 };
const TAU = Math.PI * 2;
const CAMERA_GLIDE_MS = 160;
const MAX_CLUSTER_STEPS = 40;
const VISIBLE_POINTS_DEBOUNCE_MS = 120;

function pointKey(point: MaterialPoint): string {
  return `${point.cid}|${point.x}|${point.y}|${point.z}`;
}

function prefersReducedMotion(): boolean {
  return typeof window !== 'undefined' && Boolean(window.matchMedia?.('(prefers-reduced-motion: reduce)').matches);
}

function drawSelectionRing(
  context: CanvasRenderingContext2D,
  sx: number,
  sy: number,
  radius: number,
  color: string,
  dark: boolean,
) {
  context.beginPath();
  context.arc(sx, sy, radius + 6.5, 0, TAU);
  context.strokeStyle = dark ? 'rgba(248,250,252,0.94)' : 'rgba(15,23,42,0.92)';
  context.lineWidth = 1.6;
  context.stroke();
  context.beginPath();
  context.arc(sx, sy, radius + 4.2, 0, TAU);
  context.strokeStyle = color;
  context.lineWidth = 2;
  context.stroke();
}

/**
 * Read-only canvas for the material map. Bubbles progressively split as the user zooms, then the
 * renderer switches to constant-size point dots beyond 6×. All camera math and the cluster
 * hierarchy are pure functions in the local map model.
 */
export const MaterialMapCanvas = forwardRef<MaterialMapCanvasHandle, Props>(function MaterialMapCanvas({
  map, image, imageVariant, imageLoading, imageError, onRetryImage,
  points, selectedPoint, onSelectPoint, onInspectCluster, onVisiblePointsChange,
}, ref) {
  const wrapper = useRef<HTMLDivElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const [viewport, setViewport] = useState<MapViewport>(EMPTY_VIEWPORT);
  const [camera, setCamera] = useState<MapCamera | null>(null);
  const cameraRef = useRef<MapCamera | null>(null);
  const animation = useRef<number | null>(null);
  const [glidingScale, setGlidingScale] = useState<number | null>(null);
  const dragRaf = useRef<number | null>(null);
  const pendingDragDelta = useRef<{ dx: number; dy: number }>({ dx: 0, dy: 0 });
  const hoverRaf = useRef<number | null>(null);
  const pendingHoverPoint = useRef<{ x: number; y: number } | null>(null);
  const visibleTimer = useRef<number | null>(null);
  const wasInteracting = useRef(false);
  const lastViewport = useRef<MapViewport | null>(null);
  const markers = useRef<MarkerHit[]>([]);
  const lastVisibleEmission = useRef<{
    points: readonly MaterialPoint[];
    listener: (points: readonly MaterialPoint[]) => void;
    visible: readonly MaterialPoint[];
  } | null>(null);
  const clusterCache = useRef<ClusterCache | null>(null);
  const drag = useRef<{ pointerId: number; startX: number; startY: number; lastX: number; lastY: number; moved: boolean } | null>(null);
  const [dragging, setDragging] = useState(false);
  const [hover, setHover] = useState<HoverCard | null>(null);
  const [tooltipPosition, setTooltipPosition] = useState<{ left: number; top: number } | null>(null);
  const tooltip = useRef<HTMLDivElement>(null);
  const [dark, setDark] = useState(false);

  const maxScale = useMemo(
    () => maxScaleFor(viewport, map),
    [viewport, map],
  );
  const fitScale = useMemo(() => fitCamera(viewport, map).scale, [viewport, map]);

  // While gliding across multiple zoom buckets, keep the existing cluster layer frozen so the
  // 160ms animation does not synchronously re-cluster 50k+ points on every intermediate frame.
  const clusterScale = glidingScale ?? camera?.scale ?? fitScale;
  const relativeZoom = fitScale > 0 ? clusterScale / fitScale : 1;
  const quantizedRelativeZoom = quantizedMaterialRelativeZoom(relativeZoom);
  const detailMode = isMaterialDetailZoom(clusterScale, fitScale);
  const rawPointMode = isMaterialRawPointZoom(clusterScale, fitScale);
  const quantizedScale = fitScale * quantizedRelativeZoom;
  const baseClusterLayer = useMemo(
    () => detailMode ? null : buildMaterialClusterLayer(points, quantizedScale, fitScale, MARKER_BUDGET),
    [detailMode, points, quantizedScale, fitScale],
  );
  const detailClusterLayer = useMemo<MaterialDetailLayer<MaterialPoint> | null>(
    () => detailMode && !rawPointMode
      ? buildMaterialDetailLayer(points, quantizedScale, fitScale)
      : null,
    [detailMode, rawPointMode, points, quantizedScale, fitScale],
  );
  const rawDetailLayer = useMemo<MaterialDetailLayer<MaterialPoint> | null>(
    // Raw locations do not merge by proximity, so this layer is independent of zoom and should
    // not be rebuilt while the camera glides through the 6×–30× buckets.
    () => rawPointMode ? buildRawMaterialDetailLayer(points, 1, 1) : null,
    [rawPointMode, points],
  );

  const cancelPendingDragFrame = useCallback(() => {
    if (dragRaf.current !== null) {
      cancelAnimationFrame(dragRaf.current);
      dragRaf.current = null;
    }
    pendingDragDelta.current.dx = 0;
    pendingDragDelta.current.dy = 0;
  }, []);

  const cancelPendingHoverFrame = useCallback(() => {
    if (hoverRaf.current !== null) {
      cancelAnimationFrame(hoverRaf.current);
      hoverRaf.current = null;
    }
    pendingHoverPoint.current = null;
  }, []);

  const stopCameraAnimation = useCallback(() => {
    if (animation.current !== null) {
      cancelAnimationFrame(animation.current);
      animation.current = null;
    }
    setGlidingScale(null);
  }, []);

  const applyCamera = useCallback((next: MapCamera) => {
    stopCameraAnimation();
    cancelPendingDragFrame();
    cameraRef.current = next;
    setCamera(next);
    setHover(null);
  }, [stopCameraAnimation, cancelPendingDragFrame]);

  /** Short eased transition for button/cluster moves; wheel and drag stay immediate. */
  const glideTo = useCallback((target: MapCamera, targetViewport?: MapViewport) => {
    const activeViewport = targetViewport ?? viewport;
    const activeMaxScale = maxScaleFor(activeViewport, map);
    const from = cameraRef.current;
    if (!from || prefersReducedMotion()) {
      applyCamera(target);
      return;
    }
    stopCameraAnimation();
    cancelPendingDragFrame();
    setGlidingScale(from.scale);
    const startedAt = performance.now();
    const tick = (now: number) => {
      const progress = Math.min(1, (now - startedAt) / CAMERA_GLIDE_MS);
      const eased = 1 - (1 - progress) ** 3;
      const next = clampCamera({
        scale: from.scale * (target.scale / from.scale) ** eased,
        cx: from.cx + (target.cx - from.cx) * eased,
        cy: from.cy + (target.cy - from.cy) * eased,
      }, activeViewport, map, activeMaxScale);
      cameraRef.current = next;
      setCamera(next);
      setHover(null);
      if (progress < 1) {
        animation.current = requestAnimationFrame(tick);
      } else {
        animation.current = null;
        cameraRef.current = target;
        setGlidingScale(null);
        setCamera(target);
      }
    };
    animation.current = requestAnimationFrame(tick);
  }, [viewport, map, applyCamera, stopCameraAnimation, cancelPendingDragFrame]);

  useEffect(() => {
    const canvasEl = canvas.current;
    return () => {
      if (animation.current !== null) {
        cancelAnimationFrame(animation.current);
        animation.current = null;
      }
      if (dragRaf.current !== null) {
        cancelAnimationFrame(dragRaf.current);
        dragRaf.current = null;
      }
      if (hoverRaf.current !== null) {
        cancelAnimationFrame(hoverRaf.current);
        hoverRaf.current = null;
      }
      if (visibleTimer.current !== null) {
        window.clearTimeout(visibleTimer.current);
        visibleTimer.current = null;
      }
      markers.current = [];
      clusterCache.current = null;
      lastVisibleEmission.current = null;
      if (canvasEl) {
        canvasEl.width = 0;
        canvasEl.height = 0;
      }
    };
  }, []);

  useEffect(() => {
    setDark(document.documentElement.classList.contains('dark'));
    const observer = new MutationObserver(() => setDark(document.documentElement.classList.contains('dark')));
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ['class'] });
    return () => observer.disconnect();
  }, []);

  /** Read the live layout size so callers acting right after a layout change use the new viewport. */
  const measureViewport = useCallback(() => {
    const rect = canvas.current?.getBoundingClientRect();
    if (!rect) return null;
    const next = { width: Math.max(1, Math.round(rect.width)), height: Math.max(1, Math.round(rect.height)) };
    setViewport((previous) => previous.width === next.width && previous.height === next.height ? previous : next);
    return next;
  }, []);

  useEffect(() => {
    const element = wrapper.current;
    const elementCanvas = canvas.current;
    if (!element || !elementCanvas) return;
    measureViewport();
    const observer = new ResizeObserver(measureViewport);
    observer.observe(element);
    return () => observer.disconnect();
  }, [measureViewport]);

  useEffect(() => {
    if (viewport.width < 2 || viewport.height < 2) return;
    // Skip re-clamping or cancelling an in-flight glide when zoomToPoint/resetView already
    // synchronized lastViewport to this exact layout measurement.
    if (
      lastViewport.current
      && lastViewport.current.width === viewport.width
      && lastViewport.current.height === viewport.height
      && cameraRef.current
    ) {
      return;
    }
    stopCameraAnimation();
    const previous = cameraRef.current;
    // The page keys this canvas by map id, so a new map always starts at fit.
    const next = previous && lastViewport.current
      ? resizeMaterialCamera(previous, lastViewport.current, viewport, map)
      : fitCamera(viewport, map);
    lastViewport.current = viewport;
    cameraRef.current = next;
    setCamera(next);
    setHover(null);
  }, [viewport, map, stopCameraAnimation]);

  useEffect(() => {
    setHover(null);
  }, [points, map.id]);

  useLayoutEffect(() => {
    if (!hover) {
      setTooltipPosition(null);
      return;
    }
    const element = tooltip.current;
    if (!element) return;
    const rect = element.getBoundingClientRect();
    const margin = 8;
    const gap = 12;
    const left = Math.max(margin, Math.min(viewport.width - margin - rect.width, hover.x - rect.width / 2));
    let top = hover.y - rect.height - gap;
    if (top < margin) top = hover.y + gap;
    top = Math.max(margin, Math.min(viewport.height - margin - rect.height, top));
    setTooltipPosition((previous) => previous && previous.left === left && previous.top === top
      ? previous
      : { left, top });
  }, [hover, viewport.width, viewport.height]);

  const zoomToPoint = useCallback((point: MaterialPoint) => {
    const liveViewport = measureViewport() ?? viewport;
    if (liveViewport.width < 2 || liveViewport.height < 2) return;
    lastViewport.current = liveViewport;
    glideTo(detailCameraForPoint(point, liveViewport, map), liveViewport);
  }, [viewport, map, glideTo, measureViewport]);

  const resetView = useCallback(() => {
    const liveViewport = measureViewport() ?? viewport;
    if (liveViewport.width < 2 || liveViewport.height < 2) return;
    lastViewport.current = liveViewport;
    applyCamera(fitCamera(liveViewport, map));
  }, [viewport, map, applyCamera, measureViewport]);

  useImperativeHandle(ref, () => ({ zoomToPoint, resetView }), [zoomToPoint, resetView]);

  /** Choose the current radius rung, tightening it on demand when this neighbourhood is dense. */
  const activeClusterView = useCallback((): ScreenMaterialCluster<MaterialPoint>[] => {
    if (!camera) return [];
    if (detailMode) {
      const layer = rawPointMode ? rawDetailLayer : detailClusterLayer;
      return layer
        ? visibleMaterialClusters(layer.clusters, camera, viewport, rawPointMode ? 'raw' : 'detail')
        : [];
    }
    if (!baseClusterLayer) return [];
    let cache = clusterCache.current;
    if (!cache || cache.base !== baseClusterLayer) {
      cache = { base: baseClusterLayer, active: baseClusterLayer };
      clusterCache.current = cache;
    }
    let layer = cache.active;
    let visible = visibleMaterialClusters(layer.clusters, camera, viewport, 'overview');
    let guard = 0;
    while (visible.length > MARKER_BUDGET && layer.radiusStep < MAX_CLUSTER_STEPS && guard < 16) {
      layer = growMaterialClusterLayer(points, layer, fitScale);
      cache.active = layer;
      visible = visibleMaterialClusters(layer.clusters, camera, viewport, 'overview');
      guard += 1;
    }
    return visible;
  }, [camera, viewport, detailMode, rawPointMode, rawDetailLayer, detailClusterLayer, baseClusterLayer, points, fitScale]);

  const draw = useCallback(() => {
    const element = canvas.current;
    const context = element?.getContext('2d');
    if (!element || !context || !camera || viewport.width < 2 || viewport.height < 2) return;

    const ratio = window.devicePixelRatio || 1;
    const pixelWidth = Math.max(1, Math.round(viewport.width * ratio));
    const pixelHeight = Math.max(1, Math.round(viewport.height * ratio));
    if (element.width !== pixelWidth || element.height !== pixelHeight) {
      element.width = pixelWidth;
      element.height = pixelHeight;
    }
    const { width, height } = viewport;
    const { scale, cx, cy } = camera;
    const screenX = (worldX: number) => width / 2 + (worldX - cx) * scale;
    const screenY = (worldY: number) => height / 2 + (worldY - cy) * scale;

    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    context.clearRect(0, 0, width, height);
    context.fillStyle = dark ? '#0b1220' : '#dce2e8';
    context.fillRect(0, 0, width, height);

    if (image && image.naturalWidth > 0 && image.naturalHeight > 0) {
      // Crop the source image to the visible map intersection so high-magnification draws (up to
      // 30×) avoid sampling giant off-screen coordinates or hitting GPU texture size limits.
      const viewLeft = Math.max(0, cx - width / (2 * scale));
      const viewTop = Math.max(0, cy - height / (2 * scale));
      const viewRight = Math.min(map.width, cx + width / (2 * scale));
      const viewBottom = Math.min(map.height, cy + height / (2 * scale));
      if (viewRight > viewLeft && viewBottom > viewTop) {
        const imgScaleX = image.naturalWidth / map.width;
        const imgScaleY = image.naturalHeight / map.height;
        const sx = viewLeft * imgScaleX;
        const sy = viewTop * imgScaleY;
        const sw = (viewRight - viewLeft) * imgScaleX;
        const sh = (viewBottom - viewTop) * imgScaleY;
        const dx = screenX(viewLeft);
        const dy = screenY(viewTop);
        const dw = (viewRight - viewLeft) * scale;
        const dh = (viewBottom - viewTop) * scale;
        context.save();
        if (imageVariant === 'preview') {
          context.filter = dark
            ? 'invert(0.86) hue-rotate(180deg) brightness(0.86) contrast(1.04) saturate(0.72)'
            : 'sepia(0.16) saturate(0.7) brightness(1.02) contrast(0.94)';
        }
        context.imageSmoothingEnabled = true;
        context.imageSmoothingQuality = 'high';
        context.drawImage(image, sx, sy, sw, sh, dx, dy, dw, dh);
        context.restore();
      }
    }

    // A subtle frame makes the bounds of the world explicit after zooming in.
    const left = screenX(0);
    const top = screenY(0);
    context.strokeStyle = dark ? 'rgba(148,163,184,0.24)' : 'rgba(71,85,105,0.18)';
    context.lineWidth = 1;
    context.strokeRect(left, top, map.width * scale, map.height * scale);

    markers.current = [];
    const visible = activeClusterView();

    context.save();
    if (selectedPoint) context.globalAlpha = 0.5;
    for (const cluster of visible) {
      if (rawPointMode || cluster.count === 1) {
        const point = cluster.representative;
        let color = MATERIAL_KIND_COLOR[point.kind] ?? '#94a3b8';
        let radius = detailMode ? DETAIL_SINGLE_POINT_RADIUS : SINGLE_POINT_RADIUS;
        if (rawPointMode && cluster.count > 1) {
          // Above 6× every location is a dot, including exact coordinate collisions. The
          // co-located candidates stay grouped only for hover and the click-to-inspect list.
          let dominant: MaterialKind = MATERIAL_KIND_ORDER[0];
          for (const kind of MATERIAL_KIND_ORDER) {
            if (cluster.kinds[kind] > cluster.kinds[dominant]) dominant = kind;
          }
          color = MATERIAL_KIND_COLOR[dominant] ?? '#94a3b8';
          radius = DETAIL_SINGLE_POINT_RADIUS + 1;
        }
        context.beginPath();
        context.arc(cluster.sx, cluster.sy, radius, 0, TAU);
        context.fillStyle = color;
        context.fill();
        context.lineWidth = detailMode ? 1.15 : 1.35;
        context.strokeStyle = dark ? 'rgba(8,15,30,0.94)' : 'rgba(15,23,42,0.84)';
        context.stroke();
        markers.current.push({ x: cluster.sx, y: cluster.sy, r: rawPointMode ? 10 : detailMode ? 9 : 12, cluster });
        continue;
      }

      const radius = detailMode ? detailClusterRadius(cluster.count) : clusterRadius(cluster.count);
      let dominant: MaterialKind = MATERIAL_KIND_ORDER[0];
      for (const kind of MATERIAL_KIND_ORDER) {
        if (cluster.kinds[kind] > cluster.kinds[dominant]) dominant = kind;
      }
      const accent = MATERIAL_KIND_COLOR[dominant];

      // One neutral pill per aggregate. The dominant category gets a single coloured outline, so
      // dense or mixed areas read as clean numbered bubbles instead of overlapping rings.
      context.beginPath();
      context.arc(cluster.sx, cluster.sy, radius + (detailMode ? 1 : 1.35), 0, TAU);
      context.fillStyle = dark ? 'rgba(226,232,240,0.38)' : 'rgba(15,23,42,0.2)';
      context.fill();

      context.beginPath();
      context.arc(cluster.sx, cluster.sy, radius, 0, TAU);
      context.fillStyle = dark ? '#111c30' : '#1e293b';
      context.fill();
      context.lineWidth = detailMode ? 1.7 : 2.2;
      context.strokeStyle = accent;
      context.stroke();

      context.fillStyle = '#f8fafc';
      context.font = detailMode
        ? `700 ${cluster.count >= 1000 ? 6.5 : 7.5}px ui-sans-serif, system-ui, sans-serif`
        : `700 ${cluster.count >= 1000 ? 9 : 10}px ui-sans-serif, system-ui, sans-serif`;
      context.textAlign = 'center';
      context.textBaseline = 'middle';
      context.fillText(formatCompactCount(cluster.count), cluster.sx, cluster.sy + 0.4);
      markers.current.push({ x: cluster.sx, y: cluster.sy, r: radius + (detailMode ? 3 : 4), cluster });
    }
    context.restore();

    // The exact selected candidate is always shown, even when it belongs to a remaining aggregate.
    if (selectedPoint) {
      const sx = screenX(selectedPoint.x);
      const sy = screenY(selectedPoint.y);
      if (sx > -12 && sy > -12 && sx < width + 12 && sy < height + 12) {
        const color = MATERIAL_KIND_COLOR[selectedPoint.kind];
        context.beginPath();
        context.arc(sx, sy, SINGLE_POINT_RADIUS + 1, 0, TAU);
        context.fillStyle = color;
        context.fill();
        context.lineWidth = 1.4;
        context.strokeStyle = dark ? '#f8fafc' : '#0f172a';
        context.stroke();
        drawSelectionRing(context, sx, sy, SINGLE_POINT_RADIUS + 1, color, dark);
      }
    }
  }, [camera, viewport, dark, image, imageVariant, map, selectedPoint, detailMode, rawPointMode, activeClusterView]);

  useEffect(() => {
    draw();
  }, [draw]);

  const emitVisiblePoints = useCallback((
    targetCamera: MapCamera | null,
    targetViewport: MapViewport,
    targetPoints: readonly MaterialPoint[],
  ) => {
    const visible = targetCamera && targetViewport.width >= 2 && targetViewport.height >= 2
      ? visibleMaterialPoints(targetPoints, targetCamera, targetViewport)
      : [];
    const previous = lastVisibleEmission.current;
    if (previous
      && previous.points === targetPoints
      && previous.listener === onVisiblePointsChange
      && previous.visible.length === visible.length
      && previous.visible.every((point, index) => point === visible[index])) return;
    lastVisibleEmission.current = { points: targetPoints, listener: onVisiblePointsChange, visible };
    onVisiblePointsChange(visible);
  }, [onVisiblePointsChange]);

  /**
   * Publish the viewport subset without re-rendering the entire page on every drag or glide frame:
   * - Dataset/filter changes flush immediately so the sidebar stays consistent.
   * - Active drags and glide animations defer scanning 50k+ points until interaction finishes.
   * - Rapid wheel / arrow pans debounce briefly before updating the parent snapshot.
   */
  useEffect(() => {
    if (visibleTimer.current !== null) {
      window.clearTimeout(visibleTimer.current);
      visibleTimer.current = null;
    }
    const previous = lastVisibleEmission.current;
    const sourceChanged = !previous || previous.points !== points || previous.listener !== onVisiblePointsChange;
    if (sourceChanged) {
      wasInteracting.current = dragging || glidingScale !== null;
      emitVisiblePoints(camera, viewport, points);
      return;
    }
    if (dragging || glidingScale !== null) {
      wasInteracting.current = true;
      return;
    }
    if (wasInteracting.current) {
      wasInteracting.current = false;
      emitVisiblePoints(camera, viewport, points);
      return;
    }
    visibleTimer.current = window.setTimeout(() => {
      visibleTimer.current = null;
      emitVisiblePoints(camera, viewport, points);
    }, VISIBLE_POINTS_DEBOUNCE_MS);
    return () => {
      if (visibleTimer.current !== null) {
        window.clearTimeout(visibleTimer.current);
        visibleTimer.current = null;
      }
    };
  }, [camera, viewport, points, dragging, glidingScale, onVisiblePointsChange, emitVisiblePoints]);

  const localPoint = useCallback((event: { clientX: number; clientY: number }) => {
    const rect = canvas.current?.getBoundingClientRect();
    return rect ? { x: event.clientX - rect.left, y: event.clientY - rect.top } : { x: 0, y: 0 };
  }, []);

  const describeHover = useCallback((x: number, y: number): HoverCard | null => {
    if (!camera) return null;
    let best: MarkerHit | null = null;
    let bestDistance = Infinity;
    for (const marker of markers.current) {
      const distance = Math.hypot(marker.x - x, marker.y - y);
      if (distance <= marker.r && distance < bestDistance) {
        best = marker;
        bestDistance = distance;
      }
    }
    if (!best) return null;
    const cluster = best.cluster;
    if (cluster.count === 1) {
      const point = cluster.representative;
      return {
        key: `p:${pointKey(point)}`, x: best.x, y: best.y, title: point.name,
        lines: [
          `${MATERIAL_KIND_LABEL[point.kind]} · 编号 ${point.cid}`,
          point.cond ?? '公共候选点位，无额外出现条件',
          '点击查看详情',
        ],
      };
    }
    const parts = MATERIAL_KIND_ORDER
      .filter((kind) => cluster.kinds[kind] > 0)
      .map((kind) => `${MATERIAL_KIND_LABEL[kind]} ${cluster.kinds[kind].toLocaleString('zh-CN')}`);
    if (rawPointMode) {
      return {
        key: `r:${pointKey(cluster.representative)}:${cluster.count}`,
        x: best.x, y: best.y, title: `${cluster.count.toLocaleString('zh-CN')} 个坐标重合的候选点位`, lines: [
          ...parts,
          '点击查看点位列表',
        ],
      };
    }
    const atZoomLimit = camera.scale >= maxScale * 0.995;
    return {
      key: `c:${pointKey(cluster.representative)}:${cluster.count}`,
      x: best.x, y: best.y, title: `${cluster.count.toLocaleString('zh-CN')} 个候选点位`, lines: [
        ...parts,
        atZoomLimit ? '已达最大倍率，点击查看点位列表' : '点击放大，逐层展开',
      ],
    };
  }, [camera, maxScale, rawPointMode]);

  useEffect(() => {
    const element = canvas.current;
    if (!element) return;
    const onWheel = (event: WheelEvent) => {
      if (!cameraRef.current || viewport.width < 2) return;
      event.preventDefault();
      if (!event.deltaY) return;
      stopCameraAnimation();
      const { x, y } = localPoint(event);
      const factor = wheelZoomFactor(event.deltaY);
      applyCamera(zoomCameraAt(cameraRef.current, { x, y }, factor, viewport, map, maxScale));
      onInspectCluster(null);
    };
    element.addEventListener('wheel', onWheel, { passive: false });
    return () => element.removeEventListener('wheel', onWheel);
  }, [viewport, map, maxScale, applyCamera, localPoint, stopCameraAnimation, onInspectCluster]);

  const flushPendingDrag = useCallback(() => {
    if (dragRaf.current !== null) {
      cancelAnimationFrame(dragRaf.current);
      dragRaf.current = null;
    }
    const { dx, dy } = pendingDragDelta.current;
    pendingDragDelta.current.dx = 0;
    pendingDragDelta.current.dy = 0;
    if ((dx || dy) && cameraRef.current) {
      cameraRef.current = panCameraBy(cameraRef.current, dx, dy, viewport, map, maxScale);
      setCamera(cameraRef.current);
      setHover(null);
    }
  }, [viewport, map, maxScale]);

  const handlePointerDown = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    if (event.button !== 0 || !camera) return;
    stopCameraAnimation();
    cancelPendingHoverFrame();
    const { x, y } = localPoint(event);
    drag.current = { pointerId: event.pointerId, startX: x, startY: y, lastX: x, lastY: y, moved: false };
    event.currentTarget.setPointerCapture(event.pointerId);
    setDragging(true);
    setHover(null);
  };

  const handlePointerMove = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    const { x, y } = localPoint(event);
    const state = drag.current;
    if (!state) {
      if (!camera) return;
      pendingHoverPoint.current = { x, y };
      if (hoverRaf.current === null) {
        hoverRaf.current = requestAnimationFrame(() => {
          hoverRaf.current = null;
          const nextPoint = pendingHoverPoint.current;
          pendingHoverPoint.current = null;
          if (!nextPoint || drag.current) return;
          const next = describeHover(nextPoint.x, nextPoint.y);
          setHover((previous) => previous?.key === next?.key ? previous : next);
        });
      }
      return;
    }
    if (state.pointerId !== event.pointerId) return;
    if (!cameraRef.current) return;
    const dx = x - state.lastX;
    const dy = y - state.lastY;
    state.lastX = x;
    state.lastY = y;
    if (Math.hypot(x - state.startX, y - state.startY) > 4) state.moved = true;
    if (dx || dy) {
      pendingDragDelta.current.dx += dx;
      pendingDragDelta.current.dy += dy;
      if (dragRaf.current === null) {
        dragRaf.current = requestAnimationFrame(() => {
          dragRaf.current = null;
          flushPendingDrag();
        });
      }
    }
  };

  const handlePointerUp = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    const state = drag.current;
    if (!state || state.pointerId !== event.pointerId) return;
    flushPendingDrag();
    drag.current = null;
    setDragging(false);
    if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId);
    if (state.moved || !cameraRef.current) return;
    const { x, y } = localPoint(event);
    const marker = markers.current
      .map((item) => ({ item, distance: Math.hypot(item.x - x, item.y - y) }))
      .filter(({ item, distance }) => distance <= item.r)
      .sort((a, b) => a.distance - b.distance)[0]?.item;
    if (!marker) {
      onSelectPoint(null);
      onInspectCluster(null);
      return;
    }
    const cluster = marker.cluster;
    if (cluster.count === 1) {
      onInspectCluster(null);
      onSelectPoint(cluster.representative);
      return;
    }
    if (rawPointMode) {
      // Zooming cannot separate exact coordinate collisions. Above 6× the shared dot opens all
      // co-located candidates directly instead of being drawn as a numbered aggregation bubble.
      setHover(null);
      onInspectCluster(cluster.members);
      return;
    }
    const next = zoomCameraAt(cameraRef.current, { x: marker.x, y: marker.y }, MATERIAL_ZOOM.clusterStep, viewport, map, maxScale);
    if (next.scale > cameraRef.current.scale * 1.02) {
      glideTo(next);
      onSelectPoint(null);
      onInspectCluster(null);
    } else {
      // A dense bubble cannot be split any further: expose all of its candidates, grouped for pick.
      setHover(null);
      onInspectCluster(cluster.members);
    }
  };

  const handlePointerCancel = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    if (drag.current?.pointerId !== event.pointerId) return;
    flushPendingDrag();
    drag.current = null;
    setDragging(false);
  };

  const zoomBy = (factor: number) => {
    if (!cameraRef.current) return;
    glideTo(zoomCameraAt(cameraRef.current, { x: viewport.width / 2, y: viewport.height / 2 }, factor, viewport, map, maxScale));
    onInspectCluster(null);
  };

  const handleKeyDown = (event: ReactKeyboardEvent<HTMLCanvasElement>) => {
    if (!cameraRef.current) return;
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight' || event.key === 'ArrowUp' || event.key === 'ArrowDown') {
      event.preventDefault();
      applyCamera(panCameraByArrowKey(cameraRef.current, event.key, viewport, map, maxScale));
      onInspectCluster(null);
    } else if (event.key === '+' || event.key === '=') {
      event.preventDefault();
      zoomBy(MATERIAL_ZOOM.buttonStep);
    } else if (event.key === '-') {
      event.preventDefault();
      zoomBy(1 / MATERIAL_ZOOM.buttonStep);
    } else if (event.key === '0') {
      event.preventDefault();
      resetView();
      onInspectCluster(null);
    }
  };

  const zoomRatio = camera && fitScale > 0 ? camera.scale / fitScale : 1;

  return <div ref={wrapper} className="relative h-full w-full overflow-hidden rounded-xl border border-border bg-bg-tertiary">
    <canvas
      ref={canvas}
      className={clsx('block h-full w-full touch-none outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent', dragging ? 'cursor-grabbing' : hover ? 'cursor-pointer' : 'cursor-grab')}
      tabIndex={0}
      aria-label={`${map.title}采集物地图：拖动或方向键平移、滚轮缩放，也可用加减键缩放、数字0键复位；数字气泡表示聚合点位数量，放大超过6倍后显示点状候选位置。键盘或读屏用户还可从筛选侧栏的视野点位列表逐一查看当前可见的候选点位`}
      onPointerDown={handlePointerDown}
      onPointerMove={handlePointerMove}
      onPointerUp={handlePointerUp}
      onPointerCancel={handlePointerCancel}
      onPointerLeave={() => {
        cancelPendingHoverFrame();
        if (!drag.current) setHover(null);
      }}
      onKeyDown={handleKeyDown}
    />

    {!image && imageLoading && <div className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center gap-3 bg-bg-tertiary/70 text-sm text-text-secondary">
      <Loader2 className="h-6 w-6 animate-spin text-accent" />
      正在加载地图底图…
    </div>}
    {!image && imageError && !imageLoading && <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 bg-bg-tertiary/90 p-6 text-center">
      <AlertTriangle className="h-7 w-7 text-warning" />
      <div>
        <p className="font-medium text-text-primary">地图底图加载失败</p>
        <p className="mt-1 max-w-md break-words text-xs text-text-muted">{imageError}</p>
        <p className="mt-1 text-xs text-text-muted">侧栏仍可正常浏览和筛选目录中的候选采集物点位。</p>
      </div>
      <button type="button" onClick={onRetryImage} className="flex items-center gap-1.5 rounded-lg border border-border bg-bg-primary px-3 py-1.5 text-sm hover:bg-bg-hover">
        <RefreshCw className="h-3.5 w-3.5" />重新加载
      </button>
    </div>}
    {!image && !imageLoading && !imageError && <div className="pointer-events-none absolute inset-0 flex items-center justify-center text-sm text-text-muted">暂无地图底图</div>}

    <div className="absolute right-3 top-3 z-20 flex flex-col overflow-hidden rounded-lg border border-border bg-bg-primary/95 shadow-sm backdrop-blur">
      <button type="button" title="放大（+）" aria-label="放大地图" onClick={() => zoomBy(MATERIAL_ZOOM.buttonStep)} className="p-2 text-text-secondary hover:bg-bg-hover hover:text-text-primary"><Plus className="h-4 w-4" /></button>
      <button type="button" title="缩小（-）" aria-label="缩小地图" onClick={() => zoomBy(1 / MATERIAL_ZOOM.buttonStep)} className="border-t border-border p-2 text-text-secondary hover:bg-bg-hover hover:text-text-primary"><Minus className="h-4 w-4" /></button>
      <button type="button" title="显示整张地图（0）" aria-label="显示整张地图" onClick={() => { resetView(); onInspectCluster(null); }} className="border-t border-border p-2 text-text-secondary hover:bg-bg-hover hover:text-text-primary"><Maximize2 className="h-4 w-4" /></button>
    </div>

    <div className="pointer-events-none absolute bottom-3 left-3 max-w-[calc(100%-6rem)] rounded-md bg-bg-primary/85 px-2.5 py-1 text-[11px] text-text-secondary backdrop-blur">
       滚轮或 +/- 缩放 · 拖动或方向键平移 · 点击查看点位详情；放大超过 6× 后以点状显示全部候选位置
    </div>
    <div className="pointer-events-none absolute bottom-3 right-3 rounded-md bg-bg-primary/85 px-2 py-1 font-mono text-[11px] text-text-muted backdrop-blur">{zoomRatio.toFixed(1)}×</div>

    {hover && <div
      ref={tooltip}
      role="tooltip"
      className="pointer-events-none absolute z-30 w-max rounded-lg border border-border bg-bg-primary px-3 py-2 text-xs shadow-lg"
      style={{
        left: tooltipPosition?.left ?? 0,
        top: tooltipPosition?.top ?? 0,
        maxWidth: Math.max(80, viewport.width - 16),
        visibility: tooltipPosition ? 'visible' : 'hidden',
      }}
    >
      <div className="font-semibold text-text-primary">{hover.title}</div>
      {hover.lines.map((line, index) => <div key={index} className="mt-0.5 text-text-secondary">{line}</div>)}
    </div>}
  </div>;
});
