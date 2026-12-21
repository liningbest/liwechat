# Contributing to LiWeChat

## Development setup

```bash
uv sync --extra dev --extra media
cd web
pnpm install
pnpm run build
cd ..
```

Run the checks before opening a pull request.

```bash
uv run pytest -q
cd web && pnpm run test:e2e
```

The browser tests use synthetic iPhone backups and a temporary Vault. Do not add real WeChat databases, backups, keys, exports, screenshots, or media to commits.

## Pull requests

Describe the user-visible behavior, the platform tested, and the exact commands used for verification. Changes to importers, privacy controls, exports, or packaging should include a regression test or an explicit reason why a test is not practical.
