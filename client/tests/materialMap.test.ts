import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  DETAIL_MIN_MERGE_RADIUS,
  MATERIAL_ZOOM,
  buildMaterialClusterLayer,
  buildMaterialDetailLayer,
  buildRawMaterialDetailLayer,
  clusterMaterialPoints,
  clusterRadius,
  clampCamera,
  detailCameraForPoint,
  detailClusterRadius,
  detailMergeRadiusPx,
  filterValidMaterialPoints,
  fitMaterialClusterLayerToViewport,
  fitCamera,
  formatCompactCount,
  growMaterialClusterLayer,
  isMaterialDetailZoom,
  isMaterialPointInBounds,
  isMaterialRawPointZoom,
  matchesMaterialQuery,
  materialMarkerOuterRadius,
  MARKER_BUDGET,
  maxScaleFor,
  panCameraBy,
  panCameraByArrowKey,
  quantizedMaterialRelativeZoom,
  resizeMaterialCamera,
  resolveMaterialMapImages,
  visibleMaterialClusters,
  visibleMaterialPoints,
  wheelZoomFactor,
  zoomCameraAt,
  type MaterialMapInfo,
  type MaterialPoint,
  type MapCamera,
  type MapViewport,
} from '../src/components/materials/materialMap.ts';

const viewport: MapViewport = { width: 1000, height: 700 };
const map: MaterialMapInfo = { id: 'test', title: '测试地图', width: 2000, height: 1000, image: 'maps/test.png' };

test('窗口缩窄仍保持全图，恢复窗口后保留原始点位层和相机中心', () => {
  const narrow = { width: 360, height: 640 };
  const fit = fitCamera(viewport, map);
  assert.deepEqual(resizeMaterialCamera(fit, viewport, narrow, map), fitCamera(narrow, map));
  const detail = { scale: fit.scale * 10, cx: 800, cy: 450 };
  const resized = resizeMaterialCamera(detail, viewport, narrow, map);
  assert.ok(isMaterialRawPointZoom(resized.scale, fitCamera(narrow, map).scale));
  assert.deepEqual(resizeMaterialCamera(resized, narrow, viewport, map), detail);
});

test('窗口变宽后按新视口限制边缘位置，保持 30× 上限', () => {
  const narrow = { width: 360, height: 640 };
  const edge = detailCameraForPoint({ x: 0, y: 0 }, narrow, map);
  const wide = { width: 1800, height: 450 };
  const resized = resizeMaterialCamera(edge, narrow, wide, map);
  assert.ok(Math.abs(resized.scale - maxScaleFor(wide, map)) < 1e-9);
  assert.ok(Math.abs(resized.cx * resized.scale - wide.width / 2) < 1e-9);
  assert.equal(resized.cy, edge.cy);
});

const point = (x: number, y: number, kind: MaterialPoint['kind'] = 'plant', cid = '1'): MaterialPoint => ({
  cid, name: '测试采集物', kind, x, y, z: 0,
});

test('地图底图优先复用既有地形彩图并回退至标准导航底图', () => {
  const miraland = resolveMaterialMapImages({ id: 'miraland', width: 22528, image: 'maps/miraland.png' });
  assert.deepEqual(miraland.color, { path: 'resource/navigation/terrain/miraland_color.webp', mime: 'image/webp' });
  assert.deepEqual(miraland.fallback, { path: 'resource/navigation/maps/miraland_bigmap.png', mime: 'image/png' });
  assert.equal(miraland.maxFitFactor, MATERIAL_ZOOM.maxFitFactor);

  const danqing = resolveMaterialMapImages({ id: 'danqing', width: 3072, image: 'maps/danqing.png' });
  assert.deepEqual(danqing.color, { path: 'resource/navigation/terrain/danqing_color.webp', mime: 'image/webp' });
  assert.deepEqual(danqing.fallback, { path: 'resource/navigation/maps/danqing.png', mime: 'image/png' });
  assert.equal(danqing.maxFitFactor, MATERIAL_ZOOM.maxFitFactor);

  const starsea = resolveMaterialMapImages({ id: 'starsea', width: 2560, image: 'maps/starsea.png' });
  assert.deepEqual(starsea.color, { path: 'resource/navigation/terrain/starsea_color.webp', mime: 'image/webp' });
  assert.deepEqual(starsea.fallback, { path: 'resource/navigation/maps/starsea.png', mime: 'image/png' });

  const invalidId = resolveMaterialMapImages({ id: '../evil', width: 12000, image: 'maps/unknown.png' });
  assert.equal(invalidId.color, null);
  assert.equal(invalidId.fallback.path, 'resource/navigation/maps/unknown_bigmap.png');
});

test('坐标范围校验保留合法点位并过滤越界或非有限坐标', () => {
  const okA = point(0, 0, 'plant', 'origin');
  const okB = point(2000, 1000, 'fish', 'corner');
  const outLeft = point(-1, 500, 'plant', 'out-left');
  const outBottom = point(500, 1001, 'plant', 'out-bottom');
  const nanPoint = point(Number.NaN, 500, 'plant', 'nan');
  assert.equal(isMaterialPointInBounds(okA, map), true);
  assert.equal(isMaterialPointInBounds(okB, map), true);
  assert.equal(isMaterialPointInBounds(outLeft, map), false);
  assert.equal(isMaterialPointInBounds(outBottom, map), false);
  assert.equal(isMaterialPointInBounds(nanPoint, map), false);
  const filtered = filterValidMaterialPoints([okA, outLeft, okB, outBottom, nanPoint], map);
  assert.deepEqual(filtered, [okA, okB]);
  assert.equal(filtered[0], okA);
  assert.equal(filtered[1], okB);
});

test('采集物搜索按名称包含匹配，也允许按编号查找', () => {
  assert.equal(matchesMaterialQuery('珠链蝶', '74', ''), true);
  assert.equal(matchesMaterialQuery('珠链蝶', '74', '  珠链 '), true);
  assert.equal(matchesMaterialQuery('珠链蝶', '74', '74'), true);
  assert.equal(matchesMaterialQuery('珠链蝶', '74', '#74'), true);
  assert.equal(matchesMaterialQuery('珠链蝶', '74', ' #74 '), true);
  assert.equal(matchesMaterialQuery('珠链蝶', '74', '#'), false);
  assert.equal(matchesMaterialQuery('珠链蝶', '74', '#174'), false);
  assert.equal(matchesMaterialQuery('珠链蝶', '74', '74号'), false);
  assert.equal(matchesMaterialQuery('珠链蝶', '74', '蝴蝶'), false);
});

test('初始视图完整容纳地图并保留边距', () => {
  const camera = fitCamera(viewport, map);
  assert.ok(Math.abs(camera.scale - 0.476) < 1e-9);
  assert.equal(camera.cx, 1000);
  assert.equal(camera.cy, 500);
  const renderedWidth = map.width * camera.scale;
  const renderedHeight = map.height * camera.scale;
  assert.ok(renderedWidth <= viewport.width - 47);
  assert.ok(renderedHeight <= viewport.height - 47);
});

test('缩放围绕指针位置，拖动在边缘被限制在地图内', () => {
  const camera = fitCamera(viewport, map);
  const anchor = { x: 760, y: 390 };
  const beforeX = camera.cx + (anchor.x - viewport.width / 2) / camera.scale;
  const beforeY = camera.cy + (anchor.y - viewport.height / 2) / camera.scale;
  const zoomed = zoomCameraAt(camera, anchor, 2, viewport, map);
  const afterX = zoomed.cx + (anchor.x - viewport.width / 2) / zoomed.scale;
  const afterY = zoomed.cy + (anchor.y - viewport.height / 2) / zoomed.scale;
  assert.ok(Math.abs(beforeX - afterX) < 1e-7);
  assert.ok(Math.abs(beforeY - afterY) < 1e-7);
  assert.ok(zoomed.scale > camera.scale);

  const atLimit = clampCamera({ scale: 1, cx: 1000, cy: 500 }, viewport, map, 2.25);
  const dragged = panCameraBy(atLimit, -100000, -100000, viewport, map, 2.25);
  assert.equal(dragged.cx, 1500);
  assert.equal(dragged.cy, 650);
  const back = panCameraBy(atLimit, 100000, 100000, viewport, map, 2.25);
  assert.equal(back.cx, 500);
  assert.equal(back.cy, 350);
});

test('方向键朝视野方向平移且不改变缩放，在边缘被限制在地图内', () => {
  const camera: MapCamera = { scale: 1, cx: 1000, cy: 500 };
  const right = panCameraByArrowKey(camera, 'ArrowRight', viewport, map);
  const left = panCameraByArrowKey(camera, 'ArrowLeft', viewport, map);
  const up = panCameraByArrowKey(camera, 'ArrowUp', viewport, map);
  const down = panCameraByArrowKey(camera, 'ArrowDown', viewport, map);
  assert.deepEqual(right, { scale: 1, cx: 1070, cy: 500 });
  assert.deepEqual(left, { scale: 1, cx: 930, cy: 500 });
  assert.deepEqual(up, { scale: 1, cx: 1000, cy: 430 });
  assert.deepEqual(down, { scale: 1, cx: 1000, cy: 570 });
  const back = panCameraByArrowKey(right, 'ArrowLeft', viewport, map);
  assert.deepEqual(back, camera);
  assert.equal(panCameraByArrowKey({ scale: 1, cx: 500, cy: 350 }, 'ArrowLeft', viewport, map).cx, 500);
  assert.equal(panCameraByArrowKey({ scale: 1, cx: 1500, cy: 650 }, 'ArrowDown', viewport, map).cy, 650);
});

test('所有地图固定最高到适配规模的 30×，底图分辨率不再降低缩放上限', () => {
  const fit = fitCamera(viewport, map);
  const max = maxScaleFor(viewport, map);
  assert.equal(MATERIAL_ZOOM.maxFitFactor, 30);
  assert.ok(Math.abs(max / fit.scale - 30) < 1e-9);
  assert.ok(max > fit.scale);
  assert.equal(isMaterialRawPointZoom(max, fit.scale), true);
  const zoomed = zoomCameraAt(fit, { x: 500, y: 350 }, 100000, viewport, map, max);
  assert.equal(zoomed.scale, max);
  const shrunk = zoomCameraAt(zoomed, { x: 500, y: 350 }, 0.00001, viewport, map, max);
  assert.equal(shrunk.scale, fit.scale);
  assert.equal(shrunk.cx, map.width / 2);
  assert.equal(shrunk.cy, map.height / 2);
});

test('奇迹大陆与其他底图同样封顶 30×，缩放到最大仍能显示 6× 之后的原始点层', () => {
  const miraland: MaterialMapInfo = {
    id: 'miraland', title: '奇迹大陆', width: 22528, height: 14336, image: 'maps/miraland.png',
  };
  const fit = fitCamera(viewport, miraland).scale;
  const colorMax = maxScaleFor(viewport, miraland);
  assert.ok(Math.abs(colorMax / fit - 30) < 1e-9);
  assert.ok(Math.abs(colorMax - fit * 30) < 1e-9);
  assert.ok(isMaterialDetailZoom(colorMax, fit));
  assert.equal(isMaterialDetailZoom(fit * 2.99, fit), false);
  assert.equal(isMaterialDetailZoom(fit * 3, fit), true);

  const previewMax = maxScaleFor(viewport, miraland);
  assert.equal(previewMax, colorMax);
  assert.ok(isMaterialRawPointZoom(previewMax, fit));

  const desktop: MapViewport = { width: 3840, height: 2160 };
  const desktopFit = fitCamera(desktop, miraland).scale;
  assert.ok(Math.abs(maxScaleFor(desktop, miraland) / desktopFit - 30) < 1e-9);
  assert.ok(isMaterialRawPointZoom(maxScaleFor(desktop, miraland), desktopFit));
});

test('滚轮步长有界、方向正确', () => {
  assert.equal(wheelZoomFactor(0), 1);
  assert.ok(wheelZoomFactor(-100) > 1);
  assert.ok(wheelZoomFactor(100) < 1);
  assert.ok(wheelZoomFactor(-100000) <= 1.15 + 1e-12);
  assert.ok(wheelZoomFactor(100000) >= 1 / 1.15 - 1e-12);
  assert.ok(Math.abs(wheelZoomFactor(-100) * wheelZoomFactor(100) - 1) < 1e-12);

});

test('细节层缩放按四分之一倍频程量化，桶边界稳定且映射幂等', () => {
  for (const relative of [1, 1.05, 1.18, 2 ** 0.25, 1.5, 2, 2 ** 0.5, 2 ** 0.75, 3, 4, 15.9, 16, 29.9, 30, 31.9]) {
    const quantized = quantizedMaterialRelativeZoom(relative);
    assert.equal(quantizedMaterialRelativeZoom(quantized), quantized);
    assert.ok(quantized <= relative + 1e-12);
    assert.ok(relative / quantized < 2 ** 0.25 + 1e-12);
  }
  assert.equal(quantizedMaterialRelativeZoom(2 ** 0.25), 2 ** 0.25);
  assert.equal(quantizedMaterialRelativeZoom(2 ** 0.5), 2 ** 0.5);
  assert.equal(quantizedMaterialRelativeZoom(2 ** 0.75), 2 ** 0.75);
  assert.equal(quantizedMaterialRelativeZoom(30), 2 ** (19 / 4));
  assert.equal(quantizedMaterialRelativeZoom(29.9), quantizedMaterialRelativeZoom(30));
  assert.equal(quantizedMaterialRelativeZoom(Number.NaN), 1);
  assert.equal(quantizedMaterialRelativeZoom(Number.POSITIVE_INFINITY), 1);
  assert.equal(quantizedMaterialRelativeZoom(0.5), 1);

  const miraland: MaterialMapInfo = {
    id: 'miraland', title: '奇迹大陆', width: 22528, height: 14336, image: 'maps/miraland.png',
  };
  const fit = fitCamera(viewport, miraland).scale;
  const candidates = [point(11000, 7000), point(11030, 7000)];
  const atSix = buildMaterialDetailLayer(candidates, fit * 6, fit);
  const atSixteen = buildMaterialDetailLayer(candidates, fit * 16, fit);
  const atTwentyNine = buildMaterialDetailLayer(candidates, fit * 29.9, fit);
  const atThirty = buildMaterialDetailLayer(candidates, fit * 30, fit);
  assert.equal(atSix.quantizedRelativeZoom, 2 ** (5 / 2));
  assert.equal(atSixteen.quantizedRelativeZoom, 16);
  assert.equal(atTwentyNine.quantizedRelativeZoom, quantizedMaterialRelativeZoom(30));
  assert.equal(atThirty.radiusPx, atTwentyNine.radiusPx);
  assert.equal(atThirty.worldRadius, atTwentyNine.worldRadius);
  assert.deepEqual(atThirty.clusters, atTwentyNine.clusters);
  assert.ok(atSix.radiusPx > atThirty.radiusPx);
});

test('单个候选点仍定位到满额倍率', () => {
  const miraland: MaterialMapInfo = {
    id: 'miraland', title: '奇迹大陆', width: 22528, height: 14336, image: 'maps/miraland.png',
  };
  const fit = fitCamera(viewport, miraland).scale;
  const max = maxScaleFor(viewport, miraland);
  const focused = detailCameraForPoint(point(11264, 7168), viewport, miraland);
  assert.equal(focused.scale, max);
  assert.ok(Math.abs(focused.scale / fit - 30) < 1e-9);
  assert.equal(focused.cx, 11264);
  assert.equal(focused.cy, 7168);

  const corner = detailCameraForPoint(point(0, 0), viewport, miraland);
  assert.equal(corner.scale, max);
  assert.ok(corner.cx < 11264 && corner.cy < 7168);

  const desktop: MapViewport = { width: 3840, height: 2160 };
  const desktopPoint = detailCameraForPoint(point(11264, 7168), desktop, miraland);
  const desktopFit = fitCamera(desktop, miraland).scale;
  assert.equal(desktopPoint.scale, maxScaleFor(desktop, miraland));
  assert.ok(Math.abs(desktopPoint.scale / desktopFit - 30) < 1e-9);

  const previewPoint = detailCameraForPoint(point(11264, 7168), viewport, miraland);
  assert.ok(Math.abs(previewPoint.scale / fit - 30) < 1e-9);
  assert.equal(previewPoint.scale, max);
});

test('聚合保留成员、计数、类别明细和代表点，平移不会重新分配', () => {
  const camera: MapCamera = { scale: 1, cx: 1000, cy: 500 };
  const points = [
    point(1000, 360, 'plant'),
    point(1002, 362, 'insect'),
    point(1001, 360, 'animal'),
    point(1300, 800, 'fish'),
    point(1302, 802, 'plant'),
  ];
  const clusters = clusterMaterialPoints(points, camera, viewport, 36);
  assert.equal(clusters.reduce((sum, cluster) => sum + cluster.count, 0), points.length);
  assert.equal(clusters.length, 2);
  const left = clusters.find((cluster) => cluster.count === 3)!;
  const right = clusters.find((cluster) => cluster.count === 2)!;
  assert.deepEqual(left.kinds, { plant: 1, insect: 1, animal: 1, fish: 0 });
  assert.deepEqual(right.kinds, { plant: 1, insect: 0, animal: 0, fish: 1 });
  assert.equal(left.x, 1000);
  assert.equal(left.y, 360);
  assert.ok(Math.abs(left.sx - 500) < 1e-9);
  assert.ok(clusters.every((cluster) => cluster.members.length === cluster.count));
  assert.deepEqual(new Set(clusters.flatMap((cluster) => cluster.members)), new Set(points));
  assert.ok(left.representative === points[0]);
  const panned = clusterMaterialPoints(points, { ...camera, cx: 900 }, viewport, 36);
  assert.deepEqual(
    panned.map((cluster) => cluster.members.map((member) => member.cid + ':' + member.x)),
    clusters.map((cluster) => cluster.members.map((member) => member.cid + ':' + member.x)),
  );
  assert.ok(Math.abs(panned[0].sx - clusters[0].sx - 100) < 1e-9);
  assert.ok(clusterRadius(3000) > clusterRadius(3));
  assert.equal(clusterRadius(1000000), 15.5);
});

test('点选使用当前视口的聚合结果与命中半径', () => {
  const camera: MapCamera = { scale: 1, cx: 1000, cy: 500 };
  // Far enough apart to stay separate at the hit-test radius, close enough to exercise projection.
  const points = [point(1000, 500, 'plant', 'a'), point(1060, 500, 'plant', 'b'), point(3000, 500, 'plant', 'c')];
  const visible = visibleMaterialClusters(clusterMaterialPoints(points, camera, viewport, 34), camera, viewport, 'overview');
  assert.equal(visible.length, 2);
  assert.deepEqual(visible.map((cluster) => cluster.representative.cid), ['a', 'b']);
  assert.ok(Math.abs(visible[0].sx - 500) < 1e-9);
  assert.ok(Math.abs(visible[1].sx - 560) < 1e-9);
});

test('视野点位列表只返回标记中心位于当前视口（含边缘）内的候选点', () => {
  const camera: MapCamera = { scale: 1, cx: 1000, cy: 500 };
  const onEdges = [
    point(500, 150, 'plant', 'top-left'),
    point(1000, 500, 'insect', 'center'),
    point(1500, 850, 'animal', 'bottom-right'),
  ];
  const outside = [
    point(499.99, 500, 'plant', 'left'),
    point(1000, 149.99, 'plant', 'top'),
    point(1500.01, 500, 'plant', 'right'),
    point(1000, 850.01, 'plant', 'bottom'),
    point(Number.NaN, 500, 'plant', 'invalid'),
  ];
  assert.deepEqual(
    visibleMaterialPoints([...onEdges, ...outside], camera, viewport).map((entry) => entry.cid),
    ['top-left', 'center', 'bottom-right'],
  );
  // At 2× the view covers map x∈[750,1250], y∈[325,675]: edge markers leave the list.
  assert.deepEqual(
    visibleMaterialPoints(onEdges, { ...camera, scale: 2 }, viewport).map((entry) => entry.cid),
    ['center'],
  );
  assert.deepEqual(visibleMaterialPoints(onEdges, { ...camera, scale: 0 }, viewport), []);
});

test('聚合锚点在视口外时仍列出视野内成员，并复用原来的世界合并半径', () => {
  const camera: MapCamera = { scale: 1, cx: 1000, cy: 500 };
  // The detail layer merges points within 34 world units here. The anchor sits 22 px to the
  // left of the viewport; both remaining members project to x=0 and are still within that radius
  // of the anchor, so the global cluster contains only one bubble anchored just off-screen.
  const layer = buildMaterialDetailLayer([
    point(478, 500, 'animal', 'anchor'),
    point(500, 500, 'plant', 'visible-a'),
    point(500, 508, 'insect', 'visible-b'),
  ], 1, 1);
  assert.equal(layer.worldRadius, 34);
  assert.equal(layer.clusters.length, 1);
  assert.deepEqual(layer.clusters[0].members.map((member) => member.cid), ['anchor', 'visible-a', 'visible-b']);
  assert.ok(Math.abs(viewport.width / 2 + (layer.clusters[0].x - camera.cx) * camera.scale) > 20);

  const visible = visibleMaterialClusters(layer.clusters, camera, viewport, 'detail');
  assert.equal(visible.length, 1);
  assert.equal(visible[0].count, 2);
  assert.deepEqual(new Set(visible[0].members.map((member) => member.cid)), new Set(['visible-a', 'visible-b']));
  assert.ok(visible[0].sx >= 0 && visible[0].sx <= viewport.width && visible[0].sy >= 0 && visible[0].sy <= viewport.height);

  // Hand-written / legacy clusters without a radius cannot preserve their merge geometry, but
  // their in-view members must still be listed individually rather than disappearing with the anchor.
  const legacy = visibleMaterialClusters(
    layer.clusters.map((cluster) => ({ ...cluster, worldRadius: undefined })),
    camera,
    viewport,
    'detail',
  );
  assert.equal(legacy.length, 2);
  assert.deepEqual(new Set(legacy.map((cluster) => cluster.representative.cid)), new Set(['visible-a', 'visible-b']));
  assert.ok(legacy.every((cluster) => cluster.count === 1));
});

test('气泡中心落在旧裁剪余量内但完整绘制轮廓在视口外时，拆出视野内成员', () => {
  const camera: MapCamera = { scale: 1, cx: 1000, cy: 500 };
  const candidates = [
    point(1000, 866, 'animal', 'anchor'),
    point(1000, 850, 'plant', 'visible-a'),
    point(1000, 840, 'insect', 'visible-b'),
  ];
  const overview = buildMaterialClusterLayer(candidates, 1, 1, MARKER_BUDGET);
  const detail = buildMaterialDetailLayer(candidates, 1, 1);
  for (const [mode, layer] of [['overview', overview], ['detail', detail]] as const) {
    assert.equal(layer.worldRadius, 34);
    assert.equal(layer.clusters.length, 1);
    assert.deepEqual(layer.clusters[0].members.map((member) => member.cid), ['anchor', 'visible-a', 'visible-b']);
    const anchorY = viewport.height / 2 + (layer.clusters[0].y - camera.cy) * camera.scale;
    assert.ok(anchorY > viewport.height && anchorY < viewport.height + 20, '锚点中心在旧边距内');
    assert.ok(anchorY - materialMarkerOuterRadius(layer.clusters[0], mode) > viewport.height, '气泡完全在视口下方');

    const visible = visibleMaterialClusters(layer.clusters, camera, viewport, mode);
    assert.equal(visible.length, 1);
    assert.equal(visible[0].count, 2);
    assert.deepEqual(new Set(visible[0].members.map((member) => member.cid)), new Set(['visible-a', 'visible-b']));
    const outerRadius = materialMarkerOuterRadius(visible[0], mode);
    assert.ok(visible[0].sx + outerRadius >= 0 && visible[0].sx - outerRadius <= viewport.width);
    assert.ok(visible[0].sy + outerRadius >= 0 && visible[0].sy - outerRadius <= viewport.height);
  }
});

test('标记裁剪半径覆盖实际描边、聚合光晕与重合原始点，不包含放大的命中区域', () => {
  const close = (actual: number, expected: number) => assert.ok(Math.abs(actual - expected) < 1e-12);
  close(materialMarkerOuterRadius({ count: 1 }, 'overview'), 4 + 1.35 / 2);
  close(materialMarkerOuterRadius({ count: 1 }, 'detail'), 2.5 + 1.15 / 2);
  close(materialMarkerOuterRadius({ count: 1 }, 'raw'), 2.5 + 1.15 / 2);
  close(materialMarkerOuterRadius({ count: 3 }, 'raw'), 3.5 + 1.15 / 2);
  close(materialMarkerOuterRadius({ count: 100 }, 'overview'), clusterRadius(100) + 1.35);
  close(materialMarkerOuterRadius({ count: 100 }, 'detail'), detailClusterRadius(100) + 1);
});

test('总览层受全局预算约束、保留全部点数；密集视口可继续收紧当前聚类半径', () => {
  const largeMap: MaterialMapInfo = { id: 'dense', title: '密集测试图', width: 12000, height: 8000, image: 'maps/dense.png' };
  const fit = fitCamera(viewport, largeMap);
  const max = maxScaleFor(viewport, largeMap);
  const dense: MaterialPoint[] = [];
  for (let row = 0; row < 25; row += 1) {
    for (let col = 0; col < 50; col += 1) {
      dense.push(point(5020 + col * 40, 3520 + row * 40, 'plant', `d-${row}-${col}`));
    }
  }
  assert.equal(dense.length, 1250);

  const initial = buildMaterialClusterLayer(dense, fit.scale * 6, fit.scale, MARKER_BUDGET);
  assert.equal(initial.clusters.reduce((sum, cluster) => sum + cluster.count, 0), dense.length);
  assert.ok(initial.clusters.length <= MARKER_BUDGET * 32);

  // At 12× the 6× overview layer still has too many visible bubbles in this viewport.
  const camera: MapCamera = { scale: fit.scale * 12, cx: 6000, cy: 4000 };
  assert.ok(visibleMaterialClusters(initial.clusters.map((cluster) => ({ ...cluster, x: cluster.x, y: cluster.y })),
    camera, viewport, 'overview').length > MARKER_BUDGET, 'scene should exercise viewport-specific tightening');
  const fitted = fitMaterialClusterLayerToViewport(dense, camera, viewport, fit.scale, MARKER_BUDGET);
  const visible = visibleMaterialClusters(fitted.clusters, camera, viewport, 'overview');
  assert.ok(fitted.radiusStep > initial.radiusStep);
  assert.ok(visible.length <= MARKER_BUDGET);
  assert.equal(fitted.clusters.reduce((sum, cluster) => sum + cluster.count, 0), dense.length);
  assert.ok(Math.abs(max / fit.scale - 30) < 1e-9);

  const grown = growMaterialClusterLayer(dense, initial, fit.scale);
  assert.equal(grown.radiusStep, initial.radiusStep + 1);
  assert.ok(grown.clusters.length <= initial.clusters.length);
  assert.ok(Math.abs(grown.radiusPx / initial.radiusPx - 1.25) < 1e-9);
});

test('聚合标签使用紧凑写法，提示仍可使用完整数字', () => {
  assert.equal(formatCompactCount(12), '12');
  assert.equal(formatCompactCount(1000), '1k');
  assert.equal(formatCompactCount(1250), '1.2k');
  assert.equal(formatCompactCount(50894), '51k');
});

test('高倍率详情层逐步收紧合并半径，近邻聚合而稍远的点分开', () => {
  const miraland: MaterialMapInfo = {
    id: 'miraland', title: '奇迹大陆', width: 22528, height: 14336, image: 'maps/miraland.png',
  };
  const fit = fitCamera(viewport, miraland).scale;
  const max = maxScaleFor(viewport, miraland);
  const candidates = [
    point(11000, 7000, 'plant', 'a'),
    point(11010, 7000, 'insect', 'b'),
    point(11040, 7000, 'animal', 'c'),
    point(11040, 7030, 'fish', 'd'),
  ];
  const atThree = buildMaterialDetailLayer(candidates, fit * 3, fit);
  const atSix = buildMaterialDetailLayer(candidates, fit * 6, fit);
  const atMax = buildMaterialDetailLayer(candidates, max, fit);
  assert.ok(atThree.radiusPx > atSix.radiusPx);
  assert.ok(atSix.radiusPx > atMax.radiusPx);
  assert.equal(atMax.radiusPx, DETAIL_MIN_MERGE_RADIUS);
  assert.equal(atMax.radiusPx, detailMergeRadiusPx(atMax.quantizedRelativeZoom));
  assert.equal(detailMergeRadiusPx(1000), DETAIL_MIN_MERGE_RADIUS);

  // 16×仍低于新上限：在该倍率总览层仍能合并全部四点，而30×时总览层也会继续收紧。
  const overview = buildMaterialClusterLayer(candidates, fit * 16, fit, MARKER_BUDGET);
  assert.equal(overview.clusters.length, 1);
  assert.equal(atMax.clusters.reduce((sum, cluster) => sum + cluster.count, 0), candidates.length);
  assert.equal(atMax.clusters.length, 3);
  const pair = atMax.clusters.find((cluster) => cluster.count === 2);
  assert.ok(pair);
  assert.deepEqual(new Set(pair.members.map((member) => member.cid)), new Set(['a', 'b']));
  assert.equal(atMax.clusters.filter((cluster) => cluster.count === 1).length, 2);
  assert.ok(detailClusterRadius(2) < clusterRadius(2));
  assert.ok(detailClusterRadius(1000) > detailClusterRadius(2));
  assert.ok(detailClusterRadius(1000000) < 13);
});

test('超过 6× 切换为原始点位层：不按邻近关系合并，只合并坐标完全重合的点', () => {
  const miraland: MaterialMapInfo = {
    id: 'miraland', title: '奇迹大陆', width: 22528, height: 14336, image: 'maps/miraland.png',
  };
  const viewportAtMax = { width: 1000, height: 700 };
  const fit = fitCamera(viewportAtMax, miraland).scale;
  const max = maxScaleFor(viewportAtMax, miraland);
  assert.equal(isMaterialRawPointZoom(fit * 6, fit), false);
  assert.equal(isMaterialRawPointZoom(fit * 6.0001, fit), true);
  assert.equal(isMaterialRawPointZoom(max, fit), true);
  assert.equal(isMaterialRawPointZoom(0, fit), false);
  assert.equal(isMaterialRawPointZoom(fit * 7, 0), false);
  assert.equal(isMaterialRawPointZoom(Number.NaN, fit), false);

  const candidates = [
    point(11000, 7000, 'plant', 'a'),
    point(11010, 7000, 'insect', 'b'),
    point(11050, 7000, 'animal', 'c'),
    point(11050, 7030, 'fish', 'd'),
    point(11000, 7000, 'fish', 'e'),
  ];
  // The switch is a hard zoom threshold now, not a special case only at the maximum slider step.
  const raw = buildRawMaterialDetailLayer(candidates, fit * 6.0001, fit);
  assert.equal(raw.clusters.length, 4);
  assert.equal(raw.clusters.reduce((sum, cluster) => sum + cluster.count, 0), candidates.length);
  assert.deepEqual(raw.clusters.map((cluster) => cluster.count), [2, 1, 1, 1]);
  assert.deepEqual(new Set(raw.clusters[0].members.map((member) => member.cid)), new Set(['a', 'e']));
  assert.deepEqual(raw.clusters[0].kinds, { plant: 1, insect: 0, animal: 0, fish: 1 });
  assert.ok(raw.clusters.slice(1).every((cluster) => cluster.count === 1));
  assert.equal(raw.worldRadius, 0);
  assert.equal(raw.radiusPx, 0);
  assert.equal(buildRawMaterialDetailLayer(candidates, max, fit).clusters.length, 4);
});

test('原始点模式与远离视口的聚合气泡在可见裁剪时直接跳过成员遍历', () => {
  const camera: MapCamera = { scale: 1, cx: 1000, cy: 500 };
  let accessedRawMembers = false;
  let accessedDistantMembers = false;
  const rawOffscreen = {
    x: 0,
    y: 0,
    count: 2,
    kinds: { plant: 2, insect: 0, animal: 0, fish: 0 },
    representative: point(0, 0, 'plant', 'raw-off'),
    get members(): MaterialPoint[] {
      accessedRawMembers = true;
      return [point(0, 0, 'plant', 'raw-off')];
    },
    worldRadius: 0,
  };
  const distantAggregate = {
    x: 0,
    y: 0,
    count: 5,
    kinds: { plant: 5, insect: 0, animal: 0, fish: 0 },
    representative: point(0, 0, 'plant', 'far-agg'),
    get members(): MaterialPoint[] {
      accessedDistantMembers = true;
      return [point(0, 0, 'plant', 'far-agg')];
    },
    worldRadius: 40,
  };
  assert.deepEqual(visibleMaterialClusters([rawOffscreen], camera, viewport, 'raw'), []);
  assert.equal(accessedRawMembers, false, '原始点模式视口外聚合不应遍历 members');
  assert.deepEqual(visibleMaterialClusters([distantAggregate], camera, viewport, 'overview'), []);
  assert.equal(accessedDistantMembers, false, '超出 worldRadius 包围盒的视口外聚合不应遍历 members');
});

test('内置采集目录满足通用数据不变量，且已注册地图底图资源有效', () => {
  const repository = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..');
  const root = resolve(repository, 'resource', 'navigation');
  const parsedMaps = JSON.parse(readFileSync(resolve(root, 'maps.json'), 'utf8')) as { maps: MaterialMapInfo[] };
  const catalog = JSON.parse(readFileSync(resolve(root, 'materials_catalog_v1.json'), 'utf8')) as {
    catalogs: Record<string, { id: string; name: string; kind: MaterialPoint['kind'] }>;
    spawners: Record<string, unknown[][]>;
  };
  const maps = new Map(parsedMaps.maps.map((entry) => [entry.id, entry]));
  let total = 0;
  const mapsWithSpawners = new Set<string>();
  for (const [mapId, rows] of Object.entries(catalog.spawners)) {
    const mapInfo = maps.get(mapId);
    assert.ok(mapInfo, `地图 ${mapId} 缺少 metadata`);
    assert.ok(Number.isFinite(mapInfo.width) && mapInfo.width > 0, `地图 ${mapId} 宽度无效`);
    assert.ok(Number.isFinite(mapInfo.height) && mapInfo.height > 0, `地图 ${mapId} 高度无效`);
    const images = resolveMaterialMapImages(mapInfo);
    assert.ok(existsSync(resolve(repository, images.fallback.path)), `地图 ${mapId} 缺少回退底图 ${images.fallback.path}`);
    if (images.color && existsSync(resolve(repository, images.color.path))) {
      assert.equal(images.color.mime, 'image/webp');
      const header = readFileSync(resolve(repository, images.color.path)).subarray(0, 12).toString('ascii');
      assert.ok(header.startsWith('RIFF') && header.endsWith('WEBP'), `地图 ${mapId} 的地形彩图不是有效 WebP`);
    }
    const fitScale = fitCamera(viewport, mapInfo).scale;
    assert.ok(
      Math.abs(maxScaleFor(viewport, mapInfo) / fitScale - MATERIAL_ZOOM.maxFitFactor) < 1e-9,
      `地图 ${mapId} 的最大倍率应为统一的 30×`,
    );
    assert.ok(
      maxScaleFor(viewport, mapInfo) > fitScale * MATERIAL_ZOOM.rawPointFitFactor,
      `地图 ${mapId} 的最大倍率应能让原始点层可达`,
    );
    if (rows.length > 0) mapsWithSpawners.add(mapId);
    for (const row of rows) {
      const cid = String(row[0]);
      assert.ok(catalog.catalogs[cid], `地图 ${mapId} 存在目录外的采集物 ${cid}`);
      const [x, y, z] = row.slice(1, 4).map(Number);
      assert.ok(Number.isFinite(x) && Number.isFinite(y) && Number.isFinite(z), `地图 ${mapId} 采集物 ${cid} 坐标无效`);
      assert.ok(x >= 0 && x <= mapInfo.width, `地图 ${mapId} 采集物 ${cid} X 越界: ${x}`);
      assert.ok(y >= 0 && y <= mapInfo.height, `地图 ${mapId} 采集物 ${cid} Y 越界: ${y}`);
    }
    total += rows.length;
  }
  assert.ok(mapsWithSpawners.size > 0, '采集目录应至少包含一张有候选点位的地图');
  assert.ok(total > 0, '采集目录候选点位总数应大于 0');
});
