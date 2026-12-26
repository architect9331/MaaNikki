import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  compareVersions,
  getCurrentAppVersion,
  isDebugVersion,
  isPrereleaseVersion,
  isValidVersion,
  normalizeVersion,
  parseVersion,
} from '../src/utils/version.ts';

test('normalizeVersion: 去除前导 v/V 与首尾空白', () => {
  assert.equal(normalizeVersion('v2.7.1'), '2.7.1');
  assert.equal(normalizeVersion('V2.7.1-beta.1'), '2.7.1-beta.1');
  assert.equal(normalizeVersion('  1.0.0  '), '1.0.0');
});

test('parseVersion / isValidVersion / isPrereleaseVersion: 识别正式版与预发布版', () => {
  assert.equal(isValidVersion('v2.7.1'), true);
  assert.equal(isValidVersion('v2.7.1-beta.2'), true);
  assert.equal(isValidVersion('not-a-version'), false);
  assert.equal(isValidVersion(undefined), false);

  assert.equal(isPrereleaseVersion('v2.7.1'), false);
  assert.equal(isPrereleaseVersion('v2.7.1-beta.2'), true);
  assert.equal(isPrereleaseVersion('v2.7.1-rc.1'), true);
  assert.equal(isPrereleaseVersion(undefined), false);

  const parsed = parseVersion('v2.7.1-rc.3');
  assert.ok(parsed);
  assert.equal(parsed.major, 2);
  assert.equal(parsed.minor, 7);
  assert.equal(parsed.patch, 1);
});

test('isDebugVersion: 正确区分正式版、beta/rc 可更新预发布与 DEBUG/ci/alpha 非正式版', () => {
  assert.equal(isDebugVersion(undefined), false);
  assert.equal(isDebugVersion('DEBUG_VERSION'), true);
  assert.equal(isDebugVersion('v2.7.1'), false);
  assert.equal(isDebugVersion('v2.7.1-beta.1'), false);
  assert.equal(isDebugVersion('v2.7.1-rc.2'), false);
  assert.equal(isDebugVersion('v2.7.1-ci.123'), true);
  assert.equal(isDebugVersion('v2.7.1-alpha.1'), true);
  assert.equal(isDebugVersion('v2.7.1-maanikki.73'), true);
});

test('compareVersions: 正确比较正式版、预发布版与 coerce 回退版本', () => {
  assert.ok(compareVersions('v2.7.2', 'v2.7.1') > 0);
  assert.ok(compareVersions('v2.7.1', 'v2.7.2') < 0);
  assert.equal(compareVersions('v2.7.1', '2.7.1'), 0);
  // 正式版高于同版本号预发布版
  assert.ok(compareVersions('1.6.0', '1.6.0-beta.1') > 0);
  assert.ok(compareVersions('1.6.0-beta.2', '1.6.0-beta.1') > 0);
  assert.ok(compareVersions('1.6.0-rc.1', '1.6.0-beta.9') > 0);
  // coerce 回退
  assert.ok(compareVersions('v2.8', 'v2.7.9') > 0);
});

test('getCurrentAppVersion: 测试环境未注入 __MXU_VERSION__ 时安全回退为 unknown', () => {
  assert.equal(getCurrentAppVersion(), 'unknown');
});
