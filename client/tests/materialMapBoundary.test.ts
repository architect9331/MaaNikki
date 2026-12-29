import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  buildMaterialMapBoundary,
  filterMaterialMapPoints,
  isMaterialPointInsideMap,
  type MaterialMapInfo,
  type MaterialPoint,
} from '../src/components/materials/materialMap.ts';

const map: Pick<MaterialMapInfo, 'width' | 'height'> = { width: 800, height: 400 };

function point(x: number, y: number, cid: string): MaterialPoint {
  return { cid, name: '测试采集物', kind: 'plant', x, y, z: 0 };
}

test('地图轮廓将透明像素和低透明度边缘判为地图外，并把点位坐标映射到对应采样格', () => {
  const width = 4;
  const height = 2;
  // Each cell represents 200×200 map pixels. Keep RGB non-zero to prove only alpha is classified.
  const alphas = [0, 255, 127, 128, 255, 0, 255, 10];
  const rgba = new Uint8ClampedArray(width * height * 4);
  for (const [index, alpha] of alphas.entries()) {
    rgba.set([240, 200, 160, alpha], index * 4);
  }
  const boundary = buildMaterialMapBoundary(rgba, width, height);
  assert.equal(boundary.width, width);
  assert.equal(boundary.height, height);
  assert.deepEqual([...boundary.inside], [0, 1, 0, 1, 1, 0, 1, 0]);

  assert.equal(isMaterialPointInsideMap({ x: 0, y: 0 }, map, boundary), false, '透明区域中的点应隐藏');
  assert.equal(isMaterialPointInsideMap({ x: 250, y: 10 }, map, boundary), true, '不透明区域中的点应保留');
  assert.equal(isMaterialPointInsideMap({ x: 400, y: 10 }, map, boundary), false, '低于阈值的不透明边缘不算地图');
  assert.equal(isMaterialPointInsideMap({ x: 600, y: 10 }, map, boundary), true, '达到阈值的边缘应保留');
  assert.equal(isMaterialPointInsideMap({ x: 50, y: 250 }, map, boundary), true, '应使用 Y 坐标对应的采样行');
  assert.equal(isMaterialPointInsideMap({ x: 799, y: 399 }, map, boundary), false, '最后一格也应正确判定');
  assert.equal(isMaterialPointInsideMap({ x: 800, y: 10 }, map, boundary), true, '关闭的地图边界可映射到最后一个采样格');

  for (const outside of [
    { x: -1, y: 10 },
    { x: 801, y: 10 },
    { x: 10, y: -1 },
    { x: 10, y: 401 },
  ]) {
    assert.equal(isMaterialPointInsideMap(outside, map, boundary), false, '矩形地图范围外的点应隐藏');
  }
});

test('地图轮廓过滤保留原始顺序及点位对象引用', () => {
  const rgba = new Uint8ClampedArray([
    0, 0, 0, 255,
    0, 0, 0, 0,
    0, 0, 0, 255,
    0, 0, 0, 0,
  ]);
  const boundary = buildMaterialMapBoundary(rgba, 2, 2);
  const insideFirst = point(100, 50, 'inside-first');
  const outside = point(500, 50, 'outside');
  const insideSecond = point(50, 250, 'inside-second');
  const points = [insideFirst, outside, insideSecond];
  const filtered = filterMaterialMapPoints(points, map, boundary);

  assert.deepEqual(filtered, [insideFirst, insideSecond]);
  assert.equal(filtered[0], insideFirst);
  assert.equal(filtered[1], insideSecond);
  assert.equal(points.length, 3, '过滤不应修改原数组');
});

test('全透明轮廓过滤全部候选点，全不透明轮廓保留全部候选点', () => {
  const points = [point(10, 10, 'a'), point(500, 300, 'b')];
  const transparent = buildMaterialMapBoundary(new Uint8ClampedArray(2 * 2 * 4), 2, 2);
  assert.deepEqual(filterMaterialMapPoints(points, map, transparent), []);

  const opaquePixels = new Uint8ClampedArray(2 * 2 * 4);
  for (let index = 3; index < opaquePixels.length; index += 4) opaquePixels[index] = 255;
  const opaque = buildMaterialMapBoundary(opaquePixels, 2, 2);
  assert.deepEqual(filterMaterialMapPoints(points, map, opaque), points);
});

test('地图轮廓拒绝尺寸无效或像素数据不完整的输入', () => {
  assert.throws(() => buildMaterialMapBoundary(new Uint8Array(), 0, 1), /地图轮廓尺寸无效/);
  assert.throws(() => buildMaterialMapBoundary(new Uint8Array(), 1.5, 1), /地图轮廓尺寸无效/);
  assert.throws(() => buildMaterialMapBoundary(new Uint8Array(15), 2, 2), /地图轮廓像素数据不完整/);
});
