import i18n from 'i18next';
import { initReactI18next } from 'react-i18next';
import zhCN from './locales/zh-CN';

/**
 * 支持的语言配置
 * - key: MXU 使用的语言代码（BCP 47 格式）
 * - interfaceKey: interface.json 翻译文件中使用的语言键（ProjectInterface V2 协议规范）
 */
export const SUPPORTED_LANGUAGES = {
  'zh-CN': { interfaceKey: 'zh_cn' },
  'zh-TW': { interfaceKey: 'zh_tw' },
  'en-US': { interfaceKey: 'en_us' },
  'ja-JP': { interfaceKey: 'ja_jp' },
  'ko-KR': { interfaceKey: 'ko_kr' },
} as const;

export type SupportedLanguage = keyof typeof SUPPORTED_LANGUAGES;
export type LanguagePreference = SupportedLanguage | 'system';

const DEFAULT_LANGUAGE = 'zh-CN' as const;

type LazyLanguage = Exclude<SupportedLanguage, typeof DEFAULT_LANGUAGE>;

const LOCALE_LOADERS: Record<LazyLanguage, () => Promise<{ default: Record<string, unknown> }>> = {
  'zh-TW': () => import('./locales/zh-TW'),
  'en-US': () => import('./locales/en-US'),
  'ja-JP': () => import('./locales/ja-JP'),
  'ko-KR': () => import('./locales/ko-KR'),
};

const pendingLocaleLoads = new Map<SupportedLanguage, Promise<void>>();
let languageSwitchSeq = 0;

/** 获取所有支持的语言列表 */
export const getSupportedLanguages = (): SupportedLanguage[] => {
  return Object.keys(SUPPORTED_LANGUAGES) as SupportedLanguage[];
};

/** 尝试从浏览器/系统语言推断一个支持的语言 */
export const detectSystemLanguage = (): SupportedLanguage => {
  const candidates: string[] = [];

  if (typeof navigator !== 'undefined') {
    if (Array.isArray(navigator.languages)) candidates.push(...navigator.languages);
    if (navigator.language) candidates.push(navigator.language);
  }

  // 精确匹配
  for (const c of candidates) {
    if (c in SUPPORTED_LANGUAGES) return c as SupportedLanguage;
  }

  // 前缀匹配（如 zh -> zh-CN）
  for (const c of candidates) {
    const prefix = c.split('-')[0];
    const matched = getSupportedLanguages().find((lang) => lang.startsWith(prefix));
    if (matched) return matched;
  }

  return 'en-US';
};

/** 将语言偏好解析为实际使用的语言（i18n/label 等需要具体语言） */
export const resolveLanguagePreference = (pref: LanguagePreference): SupportedLanguage => {
  return pref === 'system' ? detectSystemLanguage() : pref;
};

/** 获取 interface.json 翻译键（用于 ProjectInterface 国际化） */
export const getInterfaceLangKey = (lang: LanguagePreference | string): string => {
  const resolved = resolveLanguagePreference(
    (lang === 'system' ? 'system' : (lang as SupportedLanguage)) as LanguagePreference,
  );
  const config = SUPPORTED_LANGUAGES[resolved];
  // 默认回退到英文
  return config?.interfaceKey ?? SUPPORTED_LANGUAGES['en-US'].interfaceKey;
};

/** 从 localStorage 读取语言偏好（可能为 system） */
export const getStoredLanguagePreference = (): LanguagePreference | null => {
  const stored = localStorage.getItem('mxu-language');
  if (!stored) return null;
  if (stored === 'system') return 'system';
  if (stored in SUPPORTED_LANGUAGES) return stored as SupportedLanguage;
  return null;
};

/** 按需动态加载非默认语言包并注册到 i18next 资源表 */
export async function ensureLanguageLoaded(lang: SupportedLanguage): Promise<void> {
  if (lang === DEFAULT_LANGUAGE) {
    return;
  }
  if (i18n.hasResourceBundle(lang, 'translation')) {
    return;
  }

  const existing = pendingLocaleLoads.get(lang);
  if (existing) return existing;

  const loader = LOCALE_LOADERS[lang];
  const loadPromise = loader()
    .then((mod) => {
      i18n.addResourceBundle(lang, 'translation', mod.default, true, true);
    })
    .finally(() => {
      pendingLocaleLoads.delete(lang);
    });

  pendingLocaleLoads.set(lang, loadPromise);
  return loadPromise;
}

const resources = {
  'zh-CN': { translation: zhCN },
};

// 获取系统语言或存储的语言偏好
const getInitialLanguage = (): SupportedLanguage => {
  const storedPref = getStoredLanguagePreference();
  if (storedPref) return resolveLanguagePreference(storedPref);
  return detectSystemLanguage();
};

const initialLanguage = getInitialLanguage();

i18n.use(initReactI18next).init({
  resources,
  lng: initialLanguage,
  fallbackLng: DEFAULT_LANGUAGE,
  interpolation: {
    escapeValue: false,
  },
});

// 兼容直接调用 i18n.changeLanguage(...) 的外部代码：若目标语言包未加载则自动补载并刷新
i18n.on('languageChanged', (lng) => {
  if (lng !== DEFAULT_LANGUAGE && lng in LOCALE_LOADERS && !i18n.hasResourceBundle(lng, 'translation')) {
    const target = lng as SupportedLanguage;
    void ensureLanguageLoaded(target)
      .then(() => {
        if (i18n.language === target) {
          return i18n.changeLanguage(target);
        }
      })
      .catch(() => {
        // 加载失败时保持 fallbackLng
      });
  }
});

// 初始化检测到非默认语言时立即异步加载对应语言包
if (initialLanguage !== DEFAULT_LANGUAGE) {
  const seq = ++languageSwitchSeq;
  void ensureLanguageLoaded(initialLanguage)
    .then(() => {
      if (seq === languageSwitchSeq) {
        return i18n.changeLanguage(initialLanguage);
      }
    })
    .catch(() => {
      // 加载失败时保持 fallbackLng
    });
}

export const setLanguage = (pref: LanguagePreference) => {
  const resolved = resolveLanguagePreference(pref);
  localStorage.setItem('mxu-language', pref);
  const seq = ++languageSwitchSeq;

  if (resolved === DEFAULT_LANGUAGE || i18n.hasResourceBundle(resolved, 'translation')) {
    void i18n.changeLanguage(resolved);
    return;
  }

  void ensureLanguageLoaded(resolved)
    .then(() => {
      if (seq === languageSwitchSeq) {
        return i18n.changeLanguage(resolved);
      }
    })
    .catch(() => {
      if (seq === languageSwitchSeq) {
        void i18n.changeLanguage(DEFAULT_LANGUAGE);
      }
    });
};

export default i18n;
