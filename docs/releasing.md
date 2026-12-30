# Releasing

Pushing a `v*` tag runs [release.yml](../.github/workflows/release.yml): it runs the tests,
builds the package, pushes the container image to GHCR and publishes to PyPI. No API token is
stored anywhere; PyPI trusts this repository's workflow directly.

## Once, before the first release

1. Create a PyPI account and turn on two-factor authentication.
2. On <https://pypi.org/manage/account/publishing/> add a *pending* publisher:

   | Field | Value |
   |---|---|
   | PyPI project name | `kubepilot` |
   | Owner | `hash066` |
   | Repository name | `kubepilot` |
   | Workflow name | `release.yml` |
   | Environment name | `pypi` |

## Every release

1. Set the version in `pyproject.toml` and `kubepilot/__init__.py`, and the image tag in
   `deploy/deployment.yaml`, `deploy/smoke-test.sh`, `deploy/README.md` and `README.md`. A unit
   test fails while any of them disagree.
2. Describe the changes in `CHANGELOG.md` and merge.
3. Tag the merged commit with that version:

   ```bash
   VERSION="v$(python -c 'import kubepilot; print(kubepilot.__version__)')"
   git tag "$VERSION" && git push origin "$VERSION"
   ```

After the first release, make the GHCR package public (repository → Packages → kubepilot →
Package settings), otherwise clusters cannot pull the image.
