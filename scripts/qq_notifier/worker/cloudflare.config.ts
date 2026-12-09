import { bindings, defineConfig, triggers } from 'cf/config';

export default defineConfig({
  worker: {
    name: 'maanikki-qq-notifier',
    entrypoint: './src/index.js',
    compatibilityDate: '2026-10-31',
    compatibilityFlags: ['nodejs_compat'],
    workersDev: true,
    domains: ['qqbot.maanikki.cn'],
    env: {
      DB: bindings.d1({ id: '15439779-61ad-4ac0-af92-997212d4590d', name: 'maanikki-qq-notifier' }),
      REPOSITORY: bindings.text('architect9331/MaaNikki'),
      MAAPETIT_REPOSITORY: bindings.text('architect9331/MaaPetit'),
      SHOW_LINKS: bindings.text('true'),
      DELIVERY_ENABLED: bindings.text('true'),
      LLM_MODEL: bindings.text('gpt-6.1-sol'),
      SRA_ACTIVITY_URL: bindings.text('https://starrailassistant.top/api/v1/activity/infinitynikki.json'),
      REDEEM_TG_CHANNEL: bindings.text('infinity_nikki_weibo_code'),
      CARD_RENDERER_URL: bindings.text('https://diagnostics.maanikki.cn/qq-card-render'),
      QQ_APP_ID: bindings.secret(),
      QQ_APP_SECRET: bindings.secret(),
      GITHUB_WEBHOOK_SECRET: bindings.secret(),
      BINDING_CODE: bindings.secret(),
      ADMIN_TOKEN: bindings.secret(),
      LLM_API_KEY: bindings.secret(),
      LLM_API_BASE: bindings.secret(),
      GITHUB_OAUTH_CLIENT_ID: bindings.secret(),
      GITHUB_OAUTH_CLIENT_SECRET: bindings.secret(),
      CARD_RENDERER_TOKEN: bindings.secret(),
    },
    triggers: [triggers.scheduled({ schedule: '* * * * *' })],
    observability: {
      enabled: true,
      traces: { enabled: true },
    },
  },
});
