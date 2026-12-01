# cloudron-img-chip

Cloudron package for an internal tool that removes visible AI watermarks and AI provenance metadata from images with
[remove-ai-watermarks](https://github.com/wiltodelta/remove-ai-watermarks) 0.78.0 (MIT). Sign-in is Cloudron's `proxyAuth`.

## Layout

- `server/`: FastAPI app (`app/`) and the pinned Python set (`requirements.lock`).
- `web/`: React 19 + Vite interface, built to `web/dist` and served by the app.
- `Dockerfile`, `start.sh`, `env.sh.template`, `CloudronManifest.json`: the package.
- `test/smoke.sh`: runs the image like Cloudron (read-only root, tmpfs `/tmp` and `/run`).

## Secrets

This repository and its GHCR image are public. No credential is ever committed, baked into the image or used in CI.
S3 keys are set after install with `cloudron env set`; the app starts without them and reports `s3_configured: false`.
CI blocks the image push unless gitleaks (full git history), trufflehog (image filesystem) and an ENV/ARG name check all pass.
Every clone must enable the gitleaks hooks before its first commit: `git config core.hooksPath .githooks` (`pre-commit` scans
staged changes, `pre-push` scans the whole history). gitleaks must be the version pinned in the CI workflow.
