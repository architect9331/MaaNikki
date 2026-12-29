import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AlertTriangle, ArrowLeft, Info, ListFilter, Loader2, MapPin, RefreshCw, Search, Sprout, X } from 'lucide-react';
import { invoke } from '@tauri-apps/api/core';
import clsx from 'clsx';
import { loadMaterialCatalog, releaseRouteCaches } from '@/components/routes/routeTerrain';
import { readLocalFile } from '@/services/routeStudioService';
import { isTauri } from '@/utils/paths';
import {
  MATERIAL_KIND_COLOR, MATERIAL_KIND_LABEL, MATERIAL_KIND_ORDER,
  filterValidMaterialPoints,
  matchesMaterialQuery, normalizeMaterialQuery,
  resolveMaterialMapImages,
  type MaterialCatalogMeta, type MaterialEntry, type MaterialKind, type MaterialMapImageSource,
  type MaterialMapImageVariant, type MaterialMapInfo, type MaterialPoint,
} from './materialMap';
import { MaterialMapCanvas, type MaterialMapCanvasHandle } from './MaterialMapCanvas';

type LoadState = 'loading' | 'ready' | 'error';
type KindFilter = 'all' | MaterialKind;
type SidebarView = 'materials' | 'points';
interface ViewportPointSnapshot {
  source: readonly MaterialPoint[];
  points: readonly MaterialPoint[];
}
type MapImageState =
  | { mapId: string; status: 'loading' }
  | {
    mapId: string; status: 'ready'; image: HTMLImageElement;
    variant: MaterialMapImageVariant; colorError: string | null;
  }
  | { mapId: string; status: 'error'; error: string };

const NO_POINTS: readonly MaterialPoint[] = [];
const POINT_PAGE_SIZE = 48;
const KIND_FILTERS: readonly { value: KindFilter; label: string }[] = [
  { value: 'all', label: '全部' },
  ...MATERIAL_KIND_ORDER.map((kind) => ({ value: kind, label: MATERIAL_KIND_LABEL[kind] })),
];

function formatNumber(value: number): string {
  return value.toLocaleString('zh-CN');
}

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/**
 * Offline material marker atlas built from the navigation catalog. Everything shown here is a
 * candidate location from that shared catalog — never a live account or in-game state.
 */
export function MaterialMapPage({ onClose }: { onClose: () => void }) {
  const desktopMode = isTauri();
  const [maps, setMaps] = useState<MaterialMapInfo[]>([]);
  const [catalogs, setCatalogs] = useState<Record<string, MaterialCatalogMeta>>({});
  const [spawnersByMap, setSpawnersByMap] = useState<Record<string, MaterialPoint[]>>({});
  const [mapId, setMapId] = useState('');
  const [loadState, setLoadState] = useState<LoadState>(desktopMode ? 'loading' : 'ready');
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reloadNonce, setReloadNonce] = useState(0);

  const [query, setQuery] = useState('');
  const [kindFilter, setKindFilter] = useState<KindFilter>('all');
  const [selectedMaterialIds, setSelectedMaterialIds] = useState<ReadonlySet<string>>(() => new Set());
  const [selectedPoint, setSelectedPoint] = useState<MaterialPoint | null>(null);
  const [inspectPoints, setInspectPoints] = useState<readonly MaterialPoint[] | null>(null);
  const [sidebarView, setSidebarView] = useState<SidebarView>('materials');
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [pointPage, setPointPage] = useState(0);
  const [visibleSnapshot, setVisibleSnapshot] = useState<ViewportPointSnapshot | null>(null);
  const canvas = useRef<MaterialMapCanvasHandle>(null);
  const sidebarToggleRef = useRef<HTMLButtonElement>(null);
  const viewportListTabRef = useRef<HTMLButtonElement>(null);
  const pointDetailsCloseRef = useRef<HTMLButtonElement>(null);
  const pointListTriggerRef = useRef<HTMLButtonElement | null>(null);
  const focusPointDetailsRef = useRef(false);
  const restoreListFocusRef = useRef<HTMLButtonElement | null>(null);

  const [imageState, setImageState] = useState<MapImageState | null>(null);
  const [imageReloadNonce, setImageReloadNonce] = useState(0);

  // Release the shared 50k+ spawner cache when leaving the page, matching RouteEditorPage.
  useEffect(() => releaseRouteCaches, []);

  useEffect(() => {
    if (!desktopMode) return;
    let cancelled = false;
    setLoadState('loading');
    setLoadError(null);
    Promise.all([
      readLocalFile('resource/navigation/maps.json'),
      loadMaterialCatalog(),
    ]).then(([rawMaps, catalog]) => {
      if (cancelled) return;
      const parsed = JSON.parse(rawMaps.replace(/^\uFEFF/, '')) as { maps?: MaterialMapInfo[] };
      const nextMaps = (parsed.maps ?? []).filter((item) =>
        Boolean(item && item.id && item.title && item.image
          && Number.isFinite(item.width) && item.width > 0 && Number.isFinite(item.height) && item.height > 0));
      if (!nextMaps.length) throw new Error('地图目录为空，请确认导航资源已正确安装。');
      const withPoints = nextMaps
        .filter((item) => (catalog.spawnersByMap[item.id]?.length ?? 0) > 0)
        .sort((a, b) => (catalog.spawnersByMap[b.id]?.length ?? 0) - (catalog.spawnersByMap[a.id]?.length ?? 0));
      setMaps(nextMaps);
      setCatalogs(catalog.catalogs);
      setSpawnersByMap(catalog.spawnersByMap);
      setMapId((previous) => {
        if (withPoints.some((item) => item.id === previous)) return previous;
        return withPoints[0]?.id ?? nextMaps[0].id;
      });
      setLoadState('ready');
    }).catch((error: unknown) => {
      if (cancelled) return;
      setLoadState('error');
      setLoadError(errorText(error));
    });
    return () => { cancelled = true; };
  }, [desktopMode, reloadNonce]);

  const validPointsByMap = useMemo(() => {
    const result: Record<string, MaterialPoint[]> = {};
    for (const item of maps) {
      const raw = spawnersByMap[item.id];
      if (raw && raw.length > 0) result[item.id] = filterValidMaterialPoints(raw, item);
    }
    return result;
  }, [maps, spawnersByMap]);

  const pointCountForMap = useCallback(
    (id: string): number => validPointsByMap[id]?.length ?? spawnersByMap[id]?.length ?? 0,
    [validPointsByMap, spawnersByMap],
  );
  const availableMaps = useMemo(() => maps
    .filter((item) => pointCountForMap(item.id) > 0)
    .sort((a, b) => pointCountForMap(b.id) - pointCountForMap(a.id)), [maps, pointCountForMap]);
  const currentMap = availableMaps.find((item) => item.id === mapId) ?? null;
  const mapPoints = currentMap ? (validPointsByMap[currentMap.id] ?? NO_POINTS) : NO_POINTS;

  useEffect(() => {
    if (!desktopMode || !currentMap) {
      setImageState(null);
      return;
    }
    let cancelled = false;
    const imageMapId = currentMap.id;
    const images = resolveMaterialMapImages(currentMap);
    setImageState({ mapId: imageMapId, status: 'loading' });
    let activeImage: HTMLImageElement | null = null;
    const decode = async (source: MaterialMapImageSource): Promise<HTMLImageElement> => {
      const base64 = await invoke<string>('read_local_file_base64', { filename: source.path });
      if (cancelled) throw new Error('地图已切换。');
      return new Promise<HTMLImageElement>((resolve, reject) => {
        const next = new Image();
        activeImage = next;
        next.onload = () => {
          next.onload = null;
          next.onerror = null;
          resolve(next);
        };
        next.onerror = () => {
          next.onload = null;
          next.onerror = null;
          next.src = '';
          if (activeImage === next) activeImage = null;
          reject(new Error('无法解码地图底图文件。'));
        };
        next.src = `data:${source.mime};base64,${base64}`;
      });
    };
    // Decode only one image at a time. The 11264×7168 color artwork already needs ~308 MiB
    // while decoding; loading the standard fallback simultaneously would roughly double the peak.
    const loadFallback = async (colorError: string | null) => {
      try {
        const decoded = await decode(images.fallback);
        if (cancelled) return;
        setImageState({ mapId: imageMapId, status: 'ready', image: decoded, variant: 'preview', colorError });
      } catch (error: unknown) {
        if (cancelled) return;
        setImageState({
          mapId: imageMapId, status: 'error',
          error: colorError ?? errorText(error),
        });
      }
    };
    if (images.color) {
      void decode(images.color).then((decoded) => {
        if (cancelled) return;
        setImageState({ mapId: imageMapId, status: 'ready', image: decoded, variant: 'color', colorError: null });
      }).catch((error: unknown) => {
        if (cancelled) return;
        void loadFallback(errorText(error));
      });
    } else {
      void loadFallback(null);
    }
    return () => {
      cancelled = true;
      if (activeImage) {
        activeImage.onload = null;
        activeImage.onerror = null;
        activeImage.src = '';
        activeImage = null;
      }
    };
  }, [desktopMode, currentMap, imageReloadNonce]);

  const imageForCurrentMap = imageState?.mapId === currentMap?.id ? imageState : null;
  const image = imageForCurrentMap?.status === 'ready' ? imageForCurrentMap.image : null;
  const imageVariant: MaterialMapImageVariant = imageForCurrentMap?.status === 'ready' ? imageForCurrentMap.variant : 'preview';
  const imageLoading = Boolean(currentMap) && (!imageForCurrentMap || imageForCurrentMap.status === 'loading');
  const imageError = imageForCurrentMap?.status === 'error' ? imageForCurrentMap.error : null;
  const imageWarning = imageForCurrentMap?.status === 'ready' && imageForCurrentMap.variant === 'preview' && imageForCurrentMap.colorError
    ? '彩色地形底图加载失败，已回退标准底图。'
    : null;

  const mapMaterials = useMemo(() => {
    const counts = new Map<string, number>();
    for (const point of mapPoints) counts.set(point.cid, (counts.get(point.cid) ?? 0) + 1);
    const entries: MaterialEntry[] = [];
    for (const meta of Object.values(catalogs)) {
      const mapCount = counts.get(meta.id) ?? 0;
      if (mapCount > 0) entries.push({ ...meta, mapCount });
    }
    entries.sort((a, b) => b.mapCount - a.mapCount || a.name.localeCompare(b.name, 'zh-Hans-CN'));
    return entries;
  }, [catalogs, mapPoints]);

  const kindCounts = useMemo(() => {
    const counts: Record<MaterialKind, number> = { plant: 0, insect: 0, animal: 0, fish: 0 };
    for (const point of mapPoints) counts[point.kind] += 1;
    return counts;
  }, [mapPoints]);

  const hasFilters = normalizeMaterialQuery(query).length > 0 || kindFilter !== 'all';
  const filteredMaterials = useMemo(() => mapMaterials.filter((entry) =>
    (kindFilter === 'all' || entry.kind === kindFilter) && matchesMaterialQuery(entry.name, entry.id, query)), [mapMaterials, kindFilter, query]);
  const filteredPoints = useMemo(() => {
    if (!hasFilters) return mapPoints;
    return mapPoints.filter((point) =>
      (kindFilter === 'all' || point.kind === kindFilter) && matchesMaterialQuery(point.name, point.cid, query));
  }, [mapPoints, hasFilters, kindFilter, query]);

  // An empty selection is the default and keeps the ordinary search/category filters active.
  // Once any materials are checked, their whole-map point sets are combined (filters only drive
  // the sidebar list) so checking another search result never drops the previous selection.
  const selectedMaterials = useMemo(
    () => mapMaterials.filter((entry) => selectedMaterialIds.has(entry.id)),
    [mapMaterials, selectedMaterialIds],
  );
  const hasSelection = selectedMaterials.length > 0;
  const selectedSingleMaterial = selectedMaterials.length === 1 ? selectedMaterials[0] : null;
  const displayedPoints = useMemo(() => {
    if (!hasSelection) return filteredPoints;
    return mapPoints.filter((point) => selectedMaterialIds.has(point.cid));
  }, [filteredPoints, hasSelection, mapPoints, selectedMaterialIds]);
  // Canvas publishes viewport candidates against the exact `points` array it received. The
  // source-identity guard prevents an old viewport result from being shown after a filter change.
  const visiblePoints = visibleSnapshot?.source === displayedPoints ? visibleSnapshot.points : NO_POINTS;
  const handleVisiblePointsChange = useCallback((points: readonly MaterialPoint[]) => {
    setVisibleSnapshot({ source: displayedPoints, points });
  }, [displayedPoints]);

  const conditionStats = useMemo(() => {
    if (!hasSelection) return [] as { text: string; count: number }[];
    const stats = new Map<string, number>();
    for (const point of displayedPoints) {
      const text = point.cond?.trim() || '未标注特殊出现条件';
      stats.set(text, (stats.get(text) ?? 0) + 1);
    }
    return [...stats.entries()]
      .map(([text, count]) => ({ text, count }))
      .sort((a, b) => b.count - a.count || a.text.localeCompare(b.text, 'zh-Hans-CN'));
  }, [displayedPoints, hasSelection]);
  const inspectGroups = useMemo(() => {
    if (!inspectPoints) return [] as { condition: string; points: MaterialPoint[] }[];
    const groups = new Map<string, MaterialPoint[]>();
    for (const point of inspectPoints) {
      const condition = point.cond?.trim() || '未标注特殊出现条件';
      const list = groups.get(condition);
      if (list) list.push(point);
      else groups.set(condition, [point]);
    }
    return [...groups.entries()]
      .map(([condition, points]) => ({ condition, points }))
      .sort((a, b) => b.points.length - a.points.length || a.condition.localeCompare(b.condition, 'zh-Hans-CN'));
  }, [inspectPoints]);
  const totalCatalogPoints = useMemo(
    () => availableMaps.reduce((sum, item) => sum + pointCountForMap(item.id), 0),
    [availableMaps, pointCountForMap],
  );
  const pointPageCount = Math.max(1, Math.ceil(visiblePoints.length / POINT_PAGE_SIZE));
  const currentPointPage = Math.min(pointPage, pointPageCount - 1);
  const pointPageStart = currentPointPage * POINT_PAGE_SIZE;
  const pointPageEnd = Math.min(visiblePoints.length, pointPageStart + POINT_PAGE_SIZE);
  const pagePoints = visiblePoints.slice(pointPageStart, pointPageEnd);

  useEffect(() => {
    setPointPage(0);
  }, [visiblePoints]);

  const resetSelection = useCallback(() => {
    setSelectedMaterialIds(new Set());
    setSelectedPoint(null);
    setInspectPoints(null);
  }, []);

  const closeSidebar = useCallback(() => {
    setSidebarOpen(false);
    sidebarToggleRef.current?.focus();
  }, []);

  const drawerCloseRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!sidebarOpen) return;
    const desktop = window.matchMedia('(min-width: 48rem)');
    const dismissOnDesktop = () => {
      if (desktop.matches) setSidebarOpen(false);
    };
    drawerCloseRef.current?.focus();
    desktop.addEventListener('change', dismissOnDesktop);
    return () => desktop.removeEventListener('change', dismissOnDesktop);
  }, [sidebarOpen]);

  const handleQueryChange = (next: string) => {
    setQuery(next);
    setSelectedPoint(null);
    setInspectPoints(null);
  };

  const handleKindChange = (next: KindFilter) => {
    if (next === kindFilter) return;
    setKindFilter(next);
    setSelectedPoint(null);
    setInspectPoints(null);
  };

  const handleClearFilters = () => {
    setQuery('');
    setKindFilter('all');
    setSelectedPoint(null);
    setInspectPoints(null);
  };

  const handleToggleMaterial = (entryId: string) => {
    setSelectedMaterialIds((previous) => {
      const next = new Set(previous);
      if (next.has(entryId)) next.delete(entryId);
      else next.add(entryId);
      return next;
    });
    setSelectedPoint(null);
    setInspectPoints(null);
  };

  const handleMapChange = (nextId: string) => {
    if (nextId === mapId) return;
    setMapId(nextId);
    setSelectedMaterialIds(new Set());
    setSelectedPoint(null);
    setInspectPoints(null);
  };

  const handleInspectCluster = useCallback((points: readonly MaterialPoint[] | null) => {
    setInspectPoints(points && points.length > 0 ? points : null);
    if (points && points.length > 0) setSelectedPoint(null);
  }, []);

  const handleSelectPoint = useCallback((point: MaterialPoint | null, focusDetails = false) => {
    if (!focusDetails) pointListTriggerRef.current = null;
    focusPointDetailsRef.current = focusDetails && point !== null;
    setSelectedPoint(point);
    if (!point) return;
    setInspectPoints(null);
    // Selecting a candidate is a request to inspect it: fly all the way to the detail ceiling.
    canvas.current?.zoomToPoint(point);
  }, []);

  const handleSelectPointFromList = useCallback((point: MaterialPoint, trigger: HTMLButtonElement) => {
    pointListTriggerRef.current = trigger;
    setSidebarOpen(false);
    handleSelectPoint(point, true);
  }, [handleSelectPoint]);

  const handleClosePointDetails = useCallback(() => {
    const trigger = pointListTriggerRef.current;
    restoreListFocusRef.current = trigger;
    pointListTriggerRef.current = null;
    focusPointDetailsRef.current = false;
    setSelectedPoint(null);
  }, []);

  useEffect(() => {
    if (!selectedPoint || !focusPointDetailsRef.current) return;
    focusPointDetailsRef.current = false;
    pointDetailsCloseRef.current?.focus();
  }, [selectedPoint]);

  useEffect(() => {
    if (selectedPoint) return;
    const trigger = restoreListFocusRef.current;
    if (!trigger) return;
    restoreListFocusRef.current = null;
    // Zooming into a row resets the viewport list, so the original row may unmount after this
    // render. Wait until that render is committed, then fall back to the visible drawer toggle
    // on narrow screens or the points tab on desktop (where the toggle is CSS-hidden).
    const fallback = [sidebarToggleRef.current, viewportListTabRef.current]
      .find((element) => element && element.getClientRects().length > 0);
    const target = trigger.isConnected && trigger.getClientRects().length > 0 ? trigger : fallback;
    target?.focus();
  }, [selectedPoint]);

  useEffect(() => {
    if (!inspectPoints && !selectedPoint && !sidebarOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.isComposing || event.defaultPrevented) return;
      event.preventDefault();
      if (sidebarOpen) closeSidebar();
      else if (inspectPoints) setInspectPoints(null);
      else if (selectedPoint) handleClosePointDetails();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [inspectPoints, selectedPoint, sidebarOpen, handleClosePointDetails, closeSidebar]);

  const hiddenConditions = conditionStats.slice(2);
  const selectedPointCondition = selectedPoint?.cond?.trim() || '未标注特殊出现条件';
  const showOverlayStack = Boolean(imageWarning || hasSelection || selectedPoint || (inspectPoints && inspectPoints.length > 1));

  return <div className="flex min-h-0 flex-1 flex-col bg-bg-primary text-text-primary">
    <header className="flex flex-wrap items-center gap-3 border-b border-border bg-bg-secondary px-4 py-2.5">
      <button type="button" onClick={onClose} title="返回任务列表" aria-label="返回任务列表" className="rounded-lg p-2 hover:bg-bg-hover"><ArrowLeft className="h-4 w-4" /></button>
      <div className="flex min-w-0 items-center gap-2">
        <Sprout className="h-5 w-5 shrink-0 text-accent-secondary" />
        <div>
          <h1 className="text-sm font-semibold">采集物地图</h1>
          <p className="text-[11px] text-text-muted">公共采集物候选点位 · 离线地图标注</p>
        </div>
      </div>
      {desktopMode && loadState === 'ready' && currentMap && <button
        ref={sidebarToggleRef}
        type="button"
        onClick={() => setSidebarOpen((open) => !open)}
        aria-label={sidebarOpen ? '收起筛选侧栏' : '打开筛选侧栏'}
        aria-controls="material-map-sidebar"
        aria-expanded={sidebarOpen}
        title={sidebarOpen ? '收起筛选侧栏' : '打开筛选侧栏'}
        className={clsx('flex items-center gap-1.5 rounded-lg px-2 py-2 text-xs transition-colors md:hidden',
          sidebarOpen ? 'bg-accent/10 font-medium text-accent' : 'text-text-secondary hover:bg-bg-hover hover:text-text-primary')}
      >
        <ListFilter className="h-4 w-4" /><span>筛选</span>
      </button>}
      {desktopMode && loadState === 'ready' && currentMap && <div className="ml-auto flex flex-wrap items-center gap-2">
        <span className="hidden items-center gap-1 text-[11px] text-text-muted sm:flex"><MapPin className="h-3.5 w-3.5" />{formatNumber(totalCatalogPoints)} 个候选点位</span>
        <select
          aria-label="选择地图"
          value={currentMap.id}
          onChange={(event) => handleMapChange(event.target.value)}
          className="rounded-lg border border-border bg-bg-primary px-2.5 py-1.5 text-xs font-medium text-text-primary outline-none hover:border-border-strong focus:border-accent"
        >
          {availableMaps.map((item) => <option key={item.id} value={item.id}>{item.title}（{formatNumber(pointCountForMap(item.id))} 点）</option>)}
        </select>
      </div>}
    </header>

    {!desktopMode && <div className="flex flex-1 flex-col items-center justify-center gap-3 p-6 text-center">
      <MapPin className="h-8 w-8 text-text-muted" />
      <div>
        <p className="font-medium text-text-primary">请在桌面客户端查看采集物地图</p>
        <p className="mt-1 max-w-md text-xs leading-5 text-text-muted">离线采集物地图需要直接读取本地高清底图与采集目录文件，暂不支持在浏览器远程页面中加载。</p>
      </div>
    </div>}

    {desktopMode && loadState === 'loading' && <div className="flex flex-1 flex-col items-center justify-center gap-3 text-sm text-text-secondary">
      <Loader2 className="h-6 w-6 animate-spin text-accent" />
      正在读取采集物目录和地图元数据…
    </div>}

    {desktopMode && loadState === 'error' && <div className="flex flex-1 flex-col items-center justify-center gap-3 p-6 text-center">
      <AlertTriangle className="h-8 w-8 text-warning" />
      <div>
        <p className="font-medium text-text-primary">采集物目录加载失败</p>
        <p className="mt-1 max-w-lg break-words text-xs text-text-muted">{loadError}</p>
      </div>
      <button type="button" onClick={() => setReloadNonce((value) => value + 1)} className="flex items-center gap-1.5 rounded-lg border border-border bg-bg-secondary px-3 py-1.5 text-sm hover:bg-bg-hover">
        <RefreshCw className="h-3.5 w-3.5" />重新加载
      </button>
    </div>}

    {desktopMode && loadState === 'ready' && !currentMap && <div className="flex flex-1 flex-col items-center justify-center gap-2 text-center text-sm text-text-secondary">
      <MapPin className="h-7 w-7 text-text-muted" />
      <p>当前采集物目录中还没有地图点位。</p>
    </div>}

    {desktopMode && loadState === 'ready' && currentMap && <>
      <div className="relative flex min-h-0 flex-1">
        <aside
          id="material-map-sidebar"
          aria-label="采集物筛选栏"
          className={clsx(
            'flex w-[332px] max-w-[calc(100%_-_3rem)] shrink-0 flex-col border-r border-border bg-bg-secondary',
            'max-md:absolute max-md:inset-y-0 max-md:left-0 max-md:z-30 max-md:shadow-xl',
            !sidebarOpen && 'max-md:hidden',
          )}
        >
          <div className="space-y-2.5 border-b border-border px-3 py-3">
            <div className="flex items-center justify-between gap-2 md:hidden">
              <span className="text-xs font-medium text-text-secondary">筛选与点位</span>
              <button ref={drawerCloseRef} type="button" onClick={closeSidebar} title="收起筛选侧栏" aria-label="收起筛选侧栏" className="rounded-md p-1 text-text-muted hover:bg-bg-hover hover:text-text-primary"><X className="h-4 w-4" /></button>
            </div>
            <div className="relative">
              <Search className="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-text-muted" />
              <input
                type="search"
                value={query}
                onChange={(event) => handleQueryChange(event.target.value)}
                placeholder="搜索名称或 #编号…"
                aria-label="搜索采集物名称或编号"
                className="w-full rounded-lg border border-border bg-bg-primary py-2 pl-8 pr-8 text-sm text-text-primary [&::-webkit-search-cancel-button]:hidden outline-none placeholder:text-text-muted hover:border-border-strong focus:border-accent"
              />
              {query && <button type="button" onClick={() => handleQueryChange('')} title="清空搜索" aria-label="清空搜索" className="absolute right-2 top-1/2 -translate-y-1/2 rounded p-1 text-text-muted hover:bg-bg-hover hover:text-text-primary"><X className="h-3.5 w-3.5" /></button>}
            </div>
            <div className="grid grid-cols-5 gap-1" role="group" aria-label="按采集物类别筛选">
              {KIND_FILTERS.map((item) => {
                const active = kindFilter === item.value;
                return <button
                  key={item.value}
                  type="button"
                  aria-pressed={active}
                  onClick={() => handleKindChange(item.value)}
                  className={clsx('flex min-w-0 items-center justify-center gap-1 rounded-md border px-1 py-1.5 text-[11px] transition-colors',
                    active ? 'border-accent bg-accent/10 font-medium text-accent' : 'border-border text-text-secondary hover:bg-bg-hover hover:text-text-primary')}
                >
                  {item.value !== 'all' && <span className="h-1.5 w-1.5 shrink-0 rounded-full" style={{ background: MATERIAL_KIND_COLOR[item.value] }} />}
                  <span>{item.label}</span>
                </button>;
              })}
            </div>
            <div className="flex items-center justify-between text-[11px] text-text-muted">
              <span>{hasFilters ? (hasSelection ? '筛选命中' : '筛选结果') : `本图 ${mapMaterials.length} 种采集物`}</span>
              <span>全图 {formatNumber(filteredPoints.length)} 个候选点位</span>
            </div>
            <dl aria-label="全图类别统计" className="grid grid-cols-4 gap-1 text-center text-[11px] text-text-muted">
              {MATERIAL_KIND_ORDER.map((kind) => <div key={kind} className="rounded-md bg-bg-tertiary py-1">
                <dt>{MATERIAL_KIND_LABEL[kind]}</dt>
                <dd className="font-medium tabular-nums text-text-secondary">{formatNumber(kindCounts[kind])}</dd>
              </div>)}
            </dl>
            {hasSelection && <div className="flex items-center justify-between rounded-md bg-bg-tertiary px-2 py-1.5 text-[11px] text-text-secondary">
              <span>地图显示已选并集</span>
              <span>全图 {formatNumber(displayedPoints.length)} 个候选点位</span>
            </div>}
            <div className="grid grid-cols-2 gap-1 rounded-lg bg-bg-tertiary p-1 text-xs" role="group" aria-label="侧栏列表视图">
              <button
                type="button"
                aria-pressed={sidebarView === 'materials'}
                onClick={() => setSidebarView('materials')}
                className={clsx('rounded-md px-2 py-1.5 transition-colors',
                  sidebarView === 'materials' ? 'bg-bg-primary font-medium text-text-primary shadow-sm' : 'text-text-secondary hover:text-text-primary')}
              >采集物</button>
              <button
                ref={viewportListTabRef}
                type="button"
                aria-pressed={sidebarView === 'points'}
                onClick={() => setSidebarView('points')}
                className={clsx('rounded-md px-2 py-1.5 transition-colors',
                  sidebarView === 'points' ? 'bg-bg-primary font-medium text-text-primary shadow-sm' : 'text-text-secondary hover:text-text-primary')}
              >视野点位 {formatNumber(visiblePoints.length)}</button>
            </div>
          </div>

          {sidebarView === 'materials' ? <div className="flex-1 overflow-y-auto px-2 py-2" aria-label="采集物列表">
            {filteredMaterials.length === 0 ? <div className="flex flex-col items-center gap-2 px-4 py-12 text-center text-xs text-text-muted">
              <Search className="h-6 w-6" />
              <p>没有匹配的采集物</p>
              <p className="leading-5">换一个名称，或切回“全部”分类试试。</p>
              <button type="button" onClick={handleClearFilters} className="mt-1 rounded-lg border border-border px-3 py-1.5 text-text-secondary hover:bg-bg-hover hover:text-text-primary">清除筛选</button>
            </div> : filteredMaterials.map((entry) => {
              const active = selectedMaterialIds.has(entry.id);
              return <label
                key={entry.id}
                className={clsx('flex w-full cursor-pointer select-none items-center gap-2 rounded-lg px-2.5 py-2 text-left text-sm transition-colors',
                  active ? 'bg-accent/10 text-accent' : 'text-text-primary hover:bg-bg-hover')}
              >
                <input
                  type="checkbox"
                  checked={active}
                  onChange={() => handleToggleMaterial(entry.id)}
                  aria-label={`选择采集物 ${entry.name}`}
                  className="h-3.5 w-3.5 shrink-0 cursor-pointer rounded border-border accent-[var(--color-accent)]"
                />
                <span className="h-2.5 w-2.5 shrink-0 rounded-full" style={{ background: MATERIAL_KIND_COLOR[entry.kind] }} />
                <span className="min-w-0 flex-1 truncate">{entry.name}</span>
                <span className="shrink-0 text-[10px] text-text-muted">#{entry.id}</span>
                <span className={clsx('shrink-0 tabular-nums text-xs', active ? 'text-accent' : 'text-text-secondary')}>{formatNumber(entry.mapCount)}</span>
              </label>;
            })}
          </div> : <>
            <div className="border-b border-border px-3 py-2 text-[11px] text-text-muted">
              <div className="flex items-start gap-1.5 leading-4">
                <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                <span>仅列出当前地图视野内（含边缘）的候选点位，拖动、缩放或在地图上按方向键平移后会更新。选择点位后会放大并进入详情，窄屏会自动收起筛选栏；每页 {POINT_PAGE_SIZE} 条。</span>
              </div>
              <div className="mt-1.5 flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5 tabular-nums">
                <span>当前视野 <span className="font-semibold text-text-secondary">{formatNumber(visiblePoints.length)}</span> 个</span>
                <span>全图 <span className="font-semibold text-text-secondary">{formatNumber(displayedPoints.length)}</span> 个候选点位</span>
              </div>
            </div>
            <div className="flex-1 overflow-y-auto px-2 py-2" role="region" aria-label="候选点位列表">
              {pagePoints.length === 0 ? <div className="flex flex-col items-center gap-2 px-4 py-10 text-center text-xs text-text-muted">
                <MapPin className="h-6 w-6" />
                <p>当前视野内没有可列出的候选点位</p>
                <p className="leading-5">拖动、缩放或在地图上按方向键平移以显示更多点位，也可调整搜索、分类或已选采集物。</p>
                <button type="button" onClick={() => setSidebarView('materials')} className="mt-1 rounded-lg border border-border px-3 py-1.5 text-text-secondary hover:bg-bg-hover hover:text-text-primary">返回采集物列表</button>
              </div> : pagePoints.map((point, index) => {
                const condition = point.cond?.trim() || '未标注特殊出现条件';
                const absoluteIndex = pointPageStart + index;
                return <button
                  key={`${point.cid}|${point.x}|${point.y}|${point.z}|${absoluteIndex}`}
                  type="button"
                  aria-current={selectedPoint === point ? 'true' : undefined}
                  title={`${point.name} #${point.cid} · ${MATERIAL_KIND_LABEL[point.kind]} · ${condition}`}
                  onClick={(event) => handleSelectPointFromList(point, event.currentTarget)}
                  className={clsx('flex w-full flex-col gap-0.5 rounded-md px-2 py-1.5 text-left transition-colors hover:bg-bg-hover',
                    selectedPoint === point && 'bg-accent/10')}
                >
                  <span className="flex w-full items-center gap-2">
                    <span className="h-2 w-2 shrink-0 rounded-full" style={{ background: MATERIAL_KIND_COLOR[point.kind] }} />
                    <span className="min-w-0 flex-1 truncate text-xs text-text-primary">{point.name}</span>
                    <span className="shrink-0 text-[10px] text-text-muted">#{point.cid}</span>
                  </span>
                  <span className="block w-full truncate pl-4 text-[11px] text-text-muted">{MATERIAL_KIND_LABEL[point.kind]} · {condition}</span>
                </button>;
              })}
            </div>
            {pointPageCount > 1 && <div className="flex items-center justify-between gap-2 border-t border-border px-2 py-2 text-[11px] text-text-secondary">
              <button
                type="button"
                disabled={currentPointPage === 0}
                onClick={() => setPointPage(Math.max(0, currentPointPage - 1))}
                className="rounded-md border border-border px-2 py-1 hover:bg-bg-hover disabled:cursor-not-allowed disabled:opacity-40"
              >上一页</button>
              <span aria-live="polite" className="tabular-nums">第 {currentPointPage + 1}/{pointPageCount} 页 · {pointPageStart + 1}–{pointPageEnd}</span>
              <button
                type="button"
                disabled={currentPointPage >= pointPageCount - 1}
                onClick={() => setPointPage(Math.min(pointPageCount - 1, currentPointPage + 1))}
                className="rounded-md border border-border px-2 py-1 hover:bg-bg-hover disabled:cursor-not-allowed disabled:opacity-40"
              >下一页</button>
            </div>}
          </>}

          <div className="border-t border-border px-3 py-2.5 text-[11px] leading-4 text-text-muted">
            <div className="flex items-start gap-1.5"><Info className="mt-0.5 h-3.5 w-3.5 shrink-0" /><span>标记来自公共采集目录，仅表示候选点位，不代表实时存在或账号内可采集状态。</span></div>
          </div>
        </aside>
        {sidebarOpen && <button type="button" tabIndex={-1} aria-label="收起筛选侧栏" onClick={closeSidebar} className="absolute inset-0 z-20 cursor-default bg-black/40 md:hidden" />}

        <main inert={sidebarOpen} className="relative z-0 flex min-w-0 flex-1 flex-col">
          <div className="relative min-h-0 flex-1 p-3">
            <MaterialMapCanvas
              key={currentMap.id}
              ref={canvas}
              map={currentMap}
              image={image}
              imageVariant={imageVariant}
              imageLoading={imageLoading}
              imageError={imageError}
              onRetryImage={() => setImageReloadNonce((value) => value + 1)}
              points={displayedPoints}
              selectedPoint={selectedPoint}
              onSelectPoint={handleSelectPoint}
              onInspectCluster={handleInspectCluster}
              onVisiblePointsChange={handleVisiblePointsChange}
            />

            {/* Single top-left vertical stack so fallback warnings, multi-select summary and point
                detail/list cards never overlap each other or the top-right zoom controls. */}
            {showOverlayStack && <div className="pointer-events-none absolute bottom-14 left-6 right-[4.25rem] top-6 z-20 flex flex-col items-start gap-2.5">
              {imageWarning && <div
                role="status"
                className="pointer-events-auto flex max-w-full shrink-0 items-center gap-1.5 rounded-lg border border-border bg-bg-primary/95 px-2.5 py-1.5 text-[11px] text-text-secondary shadow-sm backdrop-blur"
              >
                <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-warning" />
                <span className="truncate" title={imageWarning}>{imageWarning}</span>
                <button type="button" onClick={() => setImageReloadNonce((value) => value + 1)} className="shrink-0 font-medium text-accent hover:underline">重试</button>
              </div>}

              {hasSelection && <div className="pointer-events-auto w-full shrink-0 rounded-xl border border-accent/30 bg-bg-primary/95 px-3.5 py-2.5 shadow-lg backdrop-blur">
                <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1.5">
                  {selectedSingleMaterial ? <>
                    <span className="h-3 w-3 rounded-full" style={{ background: MATERIAL_KIND_COLOR[selectedSingleMaterial.kind] }} />
                    <h2 className="text-base font-semibold">{selectedSingleMaterial.name}</h2>
                    <span className="rounded-md bg-bg-secondary px-1.5 py-0.5 text-[11px] text-text-secondary">{MATERIAL_KIND_LABEL[selectedSingleMaterial.kind]} · 编号 {selectedSingleMaterial.id}</span>
                    <span className="text-xs text-text-secondary">本图 {formatNumber(selectedSingleMaterial.mapCount)} 个候选点位</span>
                  </> : <>
                    <h2 className="text-base font-semibold">已选择 {selectedMaterials.length} 种采集物</h2>
                    <span className="text-xs text-text-secondary">本图共 {formatNumber(displayedPoints.length)} 个候选点位</span>
                  </>}
                  <button type="button" onClick={resetSelection} className="ml-auto flex items-center gap-1 rounded-lg border border-border bg-bg-primary px-2.5 py-1.5 text-xs text-text-secondary hover:bg-bg-hover hover:text-text-primary"><X className="h-3.5 w-3.5" />取消选择</button>
                </div>
                {selectedMaterials.length > 1 && <div className="mt-2 flex max-h-16 flex-wrap gap-1.5 overflow-y-auto" aria-label="已选采集物">
                  {selectedMaterials.map((entry) => <span key={entry.id} className="inline-flex items-center gap-1.5 rounded-md bg-bg-secondary py-1 pl-2 pr-1 text-[11px] text-text-secondary">
                    <span className="h-2 w-2 shrink-0 rounded-full" style={{ background: MATERIAL_KIND_COLOR[entry.kind] }} />
                    <span className="max-w-[180px] truncate">{entry.name}</span>
                    <span className="text-text-muted">#{entry.id}</span>
                    <button type="button" onClick={() => handleToggleMaterial(entry.id)} title={`取消选择 ${entry.name}`} aria-label={`取消选择 ${entry.name}`} className="rounded p-0.5 text-text-muted hover:bg-bg-hover hover:text-text-primary"><X className="h-3 w-3" /></button>
                  </span>)}
                </div>}
                <div className="mt-2 flex flex-wrap items-center gap-1.5 text-[11px]">
                  <span className="text-text-muted">出现条件</span>
                  {conditionStats.slice(0, 2).map((condition) => <span key={condition.text} title={condition.text} className="max-w-[min(100%,430px)] truncate rounded-md bg-bg-secondary px-2 py-1 text-text-secondary">
                    {condition.text} <span className="text-text-muted">×{formatNumber(condition.count)}</span>
                  </span>)}
                  {hiddenConditions.length > 0 && <span title={hiddenConditions.map((condition) => `${condition.text} ×${formatNumber(condition.count)}`).join('\n')} className="cursor-help rounded-md bg-bg-secondary px-2 py-1 text-text-muted">另有 {hiddenConditions.length} 类条件，点击点位查看</span>}
                </div>
              </div>}

              {selectedPoint && <div role="dialog" aria-modal="false" aria-label="点位详情" className="pointer-events-auto max-h-full w-[min(310px,100%)] shrink-0 overflow-y-auto rounded-xl border border-border bg-bg-primary/95 p-3.5 text-sm shadow-lg backdrop-blur">
                <div className="flex items-start gap-2">
                  <span className="mt-1.5 h-2.5 w-2.5 shrink-0 rounded-full" style={{ background: MATERIAL_KIND_COLOR[selectedPoint.kind] }} />
                  <div className="min-w-0 flex-1">
                    <h3 className="truncate font-semibold">{selectedPoint.name}</h3>
                    <p className="mt-0.5 text-[11px] text-text-muted">{MATERIAL_KIND_LABEL[selectedPoint.kind]} · 编号 {selectedPoint.cid}</p>
                  </div>
                  <button ref={pointDetailsCloseRef} type="button" onClick={handleClosePointDetails} title="关闭点位详情" aria-label="关闭点位详情" className="rounded-md p-1 text-text-muted hover:bg-bg-hover hover:text-text-primary"><X className="h-3.5 w-3.5" /></button>
                </div>
                <div className="mt-2.5 flex items-center text-xs text-text-secondary">
                  <button type="button" onClick={() => canvas.current?.zoomToPoint(selectedPoint)} className="rounded-md px-2 py-1 text-accent hover:bg-accent/10">定位放大</button>
                </div>
                <div className="mt-2 rounded-lg bg-bg-tertiary px-2.5 py-2 text-xs leading-5 text-text-secondary">
                  <div className="mb-0.5 flex items-center gap-1 text-[11px] font-medium text-text-muted"><Info className="h-3.5 w-3.5" />出现条件</div>
                  {selectedPointCondition}
                </div>
                <p className="mt-2 text-[11px] leading-4 text-text-muted">公共候选点位，不保证当前场景中一定刷新。</p>
              </div>}

              {inspectPoints && inspectPoints.length > 1 && <div className="pointer-events-auto flex min-h-0 max-h-[420px] w-[min(340px,100%)] flex-1 flex-col rounded-xl border border-border bg-bg-primary/95 text-sm shadow-lg backdrop-blur">
                <div className="flex items-start gap-2 border-b border-border px-3.5 py-3">
                  <div className="min-w-0 flex-1">
                    <h3 className="font-semibold">点位列表</h3>
                    <p className="mt-0.5 text-[11px] leading-4 text-text-muted">这一处密集区域包含 {formatNumber(inspectPoints.length)} 个候选点位，选择一条查看详情。</p>
                  </div>
                  <button type="button" onClick={() => setInspectPoints(null)} title="关闭点位列表（Esc）" aria-label="关闭点位列表" className="rounded-md p-1 text-text-muted hover:bg-bg-hover hover:text-text-primary"><X className="h-3.5 w-3.5" /></button>
                </div>
                <div className="min-h-0 flex-1 overflow-y-auto p-2">
                  {inspectGroups.map((group) => <section key={group.condition} className="mb-2 last:mb-0">
                    <div className="flex items-start gap-1.5 rounded-md bg-bg-tertiary px-2 py-1.5 text-[11px] leading-4 text-text-secondary">
                      <span className="min-w-0 flex-1">{group.condition}</span>
                      <span className="shrink-0 text-text-muted">×{formatNumber(group.points.length)}</span>
                    </div>
                    <div className="mt-1">
                      {group.points.map((point, index) => <button
                        key={`${point.cid}|${point.x}|${point.y}|${point.z}|${index}`}
                        type="button"
                        onClick={() => handleSelectPoint(point)}
                        className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-xs hover:bg-bg-hover"
                      >
                        <span className="h-2 w-2 shrink-0 rounded-full" style={{ background: MATERIAL_KIND_COLOR[point.kind] }} />
                        <span className="min-w-0 flex-1 truncate">{point.name}</span>
                        <span className="shrink-0 text-[10px] text-text-muted">#{point.cid}</span>
                      </button>)}
                    </div>
                  </section>)}
                </div>
                <div className="border-t border-border px-3 py-2 text-[11px] leading-4 text-text-muted">同一密集区域中的候选位置不表示当前一定刷新。</div>
              </div>}
            </div>}
          </div>
        </main>
      </div>
    </>}
  </div>;
}
