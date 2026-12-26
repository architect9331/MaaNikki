import * as semver from 'semver';

/** 规范化版本号字符串（移除前导 v / V） */
export function normalizeVersion(version: string): string {
  return version.trim().replace(/^v/i, '');
}

/**
 * 获取当前客户端构建版本号（由 Vite define 注入 __MXU_VERSION__）。
 * 在单测或未注入环境下安全回退为 `'unknown'`。
 */
export function getCurrentAppVersion(): string {
  if (typeof __MXU_VERSION__ !== 'undefined' && __MXU_VERSION__) {
    return __MXU_VERSION__;
  }
  return 'unknown';
}

/** 解析版本号为 semver.SemVer（失败返回 null） */
export function parseVersion(version: string | undefined): semver.SemVer | null {
  if (!version) return null;
  return semver.parse(normalizeVersion(version));
}

/** 判断是否为合法 semver 版本号 */
export function isValidVersion(version: string | undefined): boolean {
  if (!version) return false;
  return Boolean(semver.valid(normalizeVersion(version)));
}

/** 判断版本号是否包含预发布标签（如 -beta.1） */
export function isPrereleaseVersion(version: string | undefined): boolean {
  if (!version) return false;
  return Boolean(semver.prerelease(normalizeVersion(version)));
}

/**
 * 判断是否为非正式版本（不进行自动更新 / 禁用遥测）
 * 非正式版本定义：
 * - 版本号为 "DEBUG_VERSION"
 * - 版本号包含预发布标签，且不是 beta 或 rc（如 v2.0.2-ci.123、v1.0.0-alpha.1）
 */
export function isDebugVersion(version: string | undefined): boolean {
  if (!version) return false;
  if (version === 'DEBUG_VERSION') return true;

  const parsed = parseVersion(version);
  if (parsed) {
    if (parsed.prerelease.length > 0) {
      const UPDATEABLE_TAGS = ['beta', 'rc'];
      const isUpdateable = parsed.prerelease.some(
        (tag) => typeof tag === 'string' && UPDATEABLE_TAGS.includes(tag),
      );
      return !isUpdateable;
    }
    return false;
  }

  return false;
}

/**
 * 比较版本号（使用 semver 库处理预发布版本）
 * @returns 正数表示 v1 > v2，负数表示 v1 < v2，0 表示相等
 */
export function compareVersions(v1: string, v2: string): number {
  const normalized1 = normalizeVersion(v1);
  const normalized2 = normalizeVersion(v2);

  // 优先尝试直接解析为有效的 semver 版本（保留预发布标签如 -beta.1）
  const valid1 = semver.valid(normalized1);
  const valid2 = semver.valid(normalized2);

  if (valid1 && valid2) {
    // 两个都是有效的 semver 版本，直接比较
    // semver 规范：1.6.0 > 1.6.0-beta.1（正式版大于预发布版）
    return semver.compare(valid1, valid2);
  }

  // 如果有一个不是有效的 semver，尝试用 coerce 解析（会丢失预发布标签）
  const coerced1 = valid1 || semver.coerce(normalized1)?.version;
  const coerced2 = valid2 || semver.coerce(normalized2)?.version;

  if (coerced1 && coerced2) {
    return semver.compare(coerced1, coerced2);
  }

  // 如果 semver 完全无法解析，回退到字符串比较
  return normalized1.localeCompare(normalized2);
}
