# Publishing Identity Hub

This runbook is for maintainers releasing `identity-hub`. The `master` branch publishes the
1.x line to PyPI using Trusted Publishing. The `next` branch releases 2.x alphas through
GitHub. A separate, explicit PyPI publication can reuse the verified GitHub assets.

## Configure PyPI publishing for the 1.x line

1. Push the repository to GitHub.
2. Create a GitHub environment named `pypi`. Add required reviewers if the repository plan supports
   environment protection.
3. In the PyPI project settings, add a GitHub Trusted Publisher with these values:

   | Setting | Value |
   | --- | --- |
   | Owner | GitHub organization or user that owns the repository |
   | Repository | GitHub repository name |
   | Workflow | `release.yml` |
   | Environment | `pypi` |

4. Protect tags matching `v*` so only maintainers can create release tags.

PyPI can create a pending project during the first trusted publication. If the `identity-hub` name
is already owned by another PyPI account, choose a new distribution name in `pyproject.toml` before
the first release.

## Publish a release

1. Update `version` in `pyproject.toml` and record user-visible changes in `CHANGELOG.md`.
2. Проверьте совместимость OpenAPI с прошлым выпуском. После успешной проверки
   обновите снимок и закоммитьте `tests/web/openapi-v1.json`. Следующий выпуск
   сравнивается с этим снимком.

   ```bash
   uv run --extra litestar python scripts/openapi_snapshot.py --check
   uv run --extra litestar python scripts/openapi_snapshot.py --write
   ```

3. Run the local gate (PostgreSQL tests need Docker or `IH_TEST_DATABASE_URL`):

   ```bash
   bash scripts/check.sh
   uv build --out-dir dist
   uvx --from twine twine check dist/*
   bash scripts/check_package.sh dist
   ```

4. Merge through a pull request and wait for the required `Library CI` checks.
5. Create a GitHub Release whose tag is exactly `v<project.version>`, for example `v1.0.0a1`.

Publishing starts only after the GitHub Release is published. The workflow builds once, verifies the
wheel and source distribution, stores build provenance, and attaches both files to the GitHub Release.
The workflow in `master` also uploads the distributions to PyPI.

## Publish a pre-release from `next`

The `next` branch carries the `2.0.0aN` line while `master` keeps `1.x`. Its pinned artifacts are
available directly from the GitHub pre-release.

1. Pin the exact alpha in consuming applications. Both major versions have pre-releases on PyPI.
2. Set the version to `2.0.0aN` on `next` and add its `CHANGELOG.md` section with the schema revision.
3. Create the GitHub Release with target `next`, tag `v2.0.0aN`, and the **pre-release** option, so it is
   not shown as the latest release.
4. Never edit a migration that was part of a published pre-release. Fix it with a new migration.
5. Do not add migrations to `master` while `next` is open. Merge every `1.0.x` fix into `next`.

Projects that use `next` need their own database or `db_schema`: after its migrations, `1.x` processes
refuse to start on the same schema.

For a requested PyPI publication from `next`, wait for both GitHub assets. Use the existing
`release.yml` manual workflow with the approved publication ref and `release_tag` set to the
published tag. It verifies the attestation for each asset before uploading to PyPI. Do not rebuild.
Verify that SHA-256 digests for the wheel and sdist match between GitHub and PyPI.

## Verify the release

1. Confirm both `.whl` and `.tar.gz` files appear on the GitHub Release. Check the same files on
   PyPI for a release from `master`.
2. Install the released version in an empty environment. For a release from `next`, use the
   direct wheel URL and pin its hash in the consuming project's lockfile:

   ```bash
   uv venv --python 3.12 /tmp/identity-hub-release-check
   uv pip install --python /tmp/identity-hub-release-check/bin/python \
     "identity-hub[postgres,alembic] @ https://github.com/0cherednoq/identity-hub/releases/download/v2.0.0a2/identity_hub-2.0.0a2-py3-none-any.whl"
   /tmp/identity-hub-release-check/bin/identity-hub --help
   ```

3. Verify GitHub provenance after replacing `OWNER/REPOSITORY` and the artifact path:

   ```bash
   gh attestation verify identity_hub-1.0.0a1-py3-none-any.whl \
     --repo OWNER/REPOSITORY
   ```

## Recover from a failed release

- If validation fails before upload, fix the source, increment the version, and publish a new release.
- If PyPI already accepted a file, do not reuse that version. PyPI release files are immutable.
- If Trusted Publishing fails, verify the repository owner, repository name, `release.yml`, and
  `pypi` environment in the PyPI publisher settings. Do not add an API token as a fallback.
