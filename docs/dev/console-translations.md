# Console translations

- Every screen string lives in `apps/console/messages/en.json`; keys and `{placeholders}` / `{#tag}` syntax must survive translation.
- Language picked: `localStorage["console.locale"]`, then the browser language, then English.
- `en-XA` is a generated pseudo-locale (`pnpm --filter @llmp/console i18n:pseudo`); set it in localStorage to spot untranslated text.
- `i18n:check` (CI) fails on a key missing from `en.json`, a stale `en-XA.json`, or English left in converted JSX.
