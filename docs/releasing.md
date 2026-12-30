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

1. Set the same version in `pyproject.toml`, `kubepilot/__init__.py`, `deploy/deployment.yaml`
   and `deploy/smoke-test.sh`, and describe the changes in `CHANGELOG.md`.
2. `git tag v0.1.0 && git push origin v0.1.0`

After the first release, make the GHCR package public (repository → Packages → kubepilot →
Package settings), otherwise clusters cannot pull the image.
