# video

## Commands

Run from the repository root.

- `uv sync --locked --all-groups`: installs the workspace. After a new package or module, add `--reinstall-package <distribution>`, else its editable install stays empty.
- `uv run --locked ruff check`, `uv run --locked ruff format --check`: lint, format. `uv run --locked pyright`, `uv run --locked --directory providers/flashhead-lite pyright`: strict types.
- `uv run --locked pytest -q <named tests>`: targeted tests; CI runs `coverage run -m pytest -n auto`, its `coverage` job judges the root floor, and adds `--no-build` to every uv command, so only `[tool.uv] no-binary-package` is built.
- `git submodule update --init`, then `uv sync --locked --all-groups --project providers/flashhead-lite` and `CUDA_VISIBLE_DEVICES= uv run --locked --project providers/flashhead-lite pytest -q providers/flashhead-lite/tests`: the FlashHead lite provider; then `CUDA_VISIBLE_DEVICES= uv run --locked pytest -q -m flashhead_lite tests` starts its real worker through the service.
- `uv run --locked python scripts/check_release.py [X.Y.Z]`: every `pyproject.toml` and `packages/*/package.json` stands at one version, the given one if named.
- In `packages/browser`: `pnpm install --frozen-lockfile`, `pnpm run check` and `pnpm run build` (`dist` for the browser layer, build first); `node scripts/pack-release.js <empty directory>` packs the tarball and installs it into an empty project; `node --test --test-randomize scripts/*.test.js` tests them.
- `uv run --locked playwright install chromium` once, then `probe-run uv run --locked pytest -q -m browser tests`: the browser layer, headless, one worker.
- With `VIDEO_BROWSER_COVERAGE_DIR` naming a directory, the browser layer writes Chromium's page coverage there; `node scripts/page-coverage-report.js <it>` in `packages/browser` makes `coverage/coverage-browser.lcov`.
- `quality check`: the static check, run after `git add` (it reads the index); `--fix` records the debt baseline.

## Rules

- The service imports the wire's types from `packages/client` and copies none.
- A provider is reached only through the port in `providers/provider-contract`, in a child process only `provider_process.py` starts; `card.py` starts `nvidia-smi`. The service fetches, checks and decodes images, a provider never does, the service imports no provider, and a provider imports neither the service nor the client. `looks.py` alone fetches, at start; nothing fetches in a session.
- The `fake` provider is a development dependency: no image installs it.
- The submodule `providers/flashhead-lite/soulx-flashhead` stays unchanged; adaptations live in the provider's own modules.
- A new mandatory CI job is added by its display name to `mandatory_jobs` in `quality/config.toml`; the required check is `quality / verdict`.
- A new root entry is declared in `quality/config.toml` with a reason, or lives in its owner's directory.
- `sonar-project.properties` carries only the keys the quality gate allows.
- The browser layer's lcov is `coverage-browser.lcov`, with paths from the repository root; CI's `coverage` job merges it with `coverage-root.xml`. CI runs each script in `packages/browser/scripts` with its sibling test in one `mcr` pass, `MCR_LCOV_FILE` naming `coverage-browser-pack.lcov` or `coverage-browser-report.lcov`; no coverage exclusion hides them.
- Coverage reports are `coverage-<job>.xml`, written without `relative_files`: SonarCloud's module per uv workspace member resolves each file against the absolute `<source>`.

## Owners

- `packages/browser` owns the browser side of a viewer, `watch`.
- `docs/wire.md` owns the wire's ruled behaviour.

## Documents

- `README.md`: when you start the service.
- `docs/VISION.md`: when you judge whether a change still serves the service's purpose.
- `docs/ARCHITECTURE.md`: when you change a building block, the trust model or delivery.
- `docs/wire.md`: when you change or call the wire.
- `docs/configuration.md`: when you change a setting, the look file or the caller file.
- `docs/runbooks/`: when you run the card proof or the live page.
