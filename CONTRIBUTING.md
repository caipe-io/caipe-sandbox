# Contributing

Use small, focused pull requests with Conventional Commit titles. Run the
applicable checks below before committing. Include images or a video for visual
changes; describe the verification performed.

## Local checks

Python uses uv and a committed lock; the browser uses npm and a committed lock.
Both use a 7-day dependency release delay and reviewed security
or SDK compatibility exceptions. Use the checked-in lockfiles for builds.

```sh
make test
make docs
```

`make test` runs Python, browser and chart checks. Helm 3.17+ is needed for
chart tests. Set `PORTAL_TEST_DATABASE_URL` to a disposable PostgreSQL database
to exercise that engine too; the SQLite contract always runs. CI supplies a
PostgreSQL service and runs both engines. No real Kubernetes credentials are
required for these checks.

For a loopback-only, fake-identity portal, use `make preview`. Do not expose
this development server or put the test harness in a production command.

## Images and private extensions

```sh
docker build -f apps/portal/Dockerfile -t sandbox-portal:local .
docker build -f sandbox-images/default/Dockerfile -t sandbox-default:local .
```

The default image contains a persistent shell and `sandbox-start` /
`sandbox-control`; it does not install or sign into agent products. A private
image can derive from it or copy `sandbox-images/common-tools/sandbox/`, add its own
binaries and startup/service files, and keep its Dockerfile and registry private.
Point the deployment-managed profile at that image's immutable digest. Neither
private image builds nor private deployment values belong in this repository.

Adapters stay under `portal/integrations/<service>/` and the matching browser
integration directory. Native API shapes stay in profiles; new integrations
should not add product-specific policy to core routes or storage.

## CI and releases

The main workflow, `.github/workflows/ci.yml`, uses GitHub-hosted runners:

1. Verify Python (SQLite/PostgreSQL), browser, packaged charts and documentation.
2. Build portal/default images on native Linux amd64 and arm64 runners. Audit
   dependencies and scan each final immutable image, keeping JSON reports/SBOMs.
3. On main or a version tag only, push the tested images to GHCR, combine their
   platform manifests and package the chart with those exact image digests.

### Who can run CI and publish

- Ordinary PR checks use read-only repository access. This repository requires
  approval for every external contributor's fork PR. A maintainer with write
  access can approve checks after reviewing the diff, including workflow
  changes. Approval does not authorize publishing.
- Repository admins own the `dev-image/**` branch prefix and release tags.
  An admin must trigger temporary publishing, merge to publish from main,
  or push the release tag. The original actor and anyone rerunning a
  publisher must both still have admin permission. This also applies to
  Pages deployment, manual runs and manual cleanup. A permission lookup
  failure stops the job. The initial scheduled cleanup runs automatically.
- A manual build requires protected `main` or a protected version tag.
  GitHub can still show the Run workflow button to writers. The workflow
  checks permissions before checkout, and each publisher checks again
  before using any write capability.

Repository admins should enable **Require approval for all external contributors**
and **Require actions to be pinned to a full-length commit SHA** under
**Settings → Actions → General**. Keep the token read-only by default and
disable Actions approving PRs. Under **Settings → Rules → Rulesets**, restrict
creation, updates and deletion of `dev-image/**/*` branches and `v[0-9]*`
tags to repository admins. Protect `main` with reviewed pull requests.
These settings are separate from the workflow files. Treat repository write
access as trusted because writers can propose and run different workflow
definitions on their own branches.

### Test an unmerged portal in dev

Use a same-repository branch named `dev-image/<topic>` and open a PR against
`main`. Drafts work. Only use this prefix for trusted work intended for dev.
Ordinary PRs and forks publish nothing. After tests, docs and both architecture
scans pass, **Publish temporary portal image** combines the already scanned
portal images from that run. It publishes only to
`ghcr.io/<owner>/caipe-sandbox-portal-pr`. The run summary identifies the PR
head, tested merge SHA and Helm `image.repository` and `image.digest` values.

1. Check the head against the PR. Use the exact digest from the successful run.
   For a private package, configure registry read access in the test cluster.
2. Keep the current chart for compatible changes. For chart changes, use the
   `chart-preview` artifact from the same run in an isolated install. Test schema
   changes against a disposable database before upgrading a shared environment.
3. Revert both image overrides after testing. Refresh or remove the pin before
   14 days. The daily cleanup targets only expired PR versions in the temporary
   package. Artifact retention is separate.

No cluster credentials or deployment steps belong in the PR workflow. Rehearse
the final main or release digests in dev before promoting those same pins
together. Never promote the temporary package to production.

### Releases

Main publishes
`sha-<commit>` image tags and a unique `<chart version>-dev.<commit>` OCI chart.
For a release, update the main chart's `version` and `appVersion` together, merge
that change, then push a matching `vMAJOR.MINOR.PATCH` tag. The workflow rejects
mismatches. Stable tags are not moved by normal main builds; protect `v*` tags
with a repository ruleset and disallow updates/deletion.

Packages are `ghcr.io/<owner>/caipe-sandbox-portal`,
`ghcr.io/<owner>/caipe-sandbox-default` and
`oci://ghcr.io/<owner>/charts/caipe-sandbox`. These need package-write access for
GitHub Actions. Make the packages public when the repository is opened; the
workflow does not change repository or package visibility. No cloud account,
Vault, internal runners, SRE chart repository or release App token is required.

Review fixed HIGH/CRITICAL scan findings before publication. Unfixed/vendor
limitations must be tracked as a concrete accepted risk in GitHub; do not patch
vendor images or silently broaden exclusions. Scanner pinning, network-isolated
image scans and credential isolation are retained in `build/scan-image.sh`.

CRDs use native Helm `crds/` semantics: installation is automatic, upgrades
require an operator's reviewed CRD update. See the packaging guide for schema
migration and runtime choices. Database schema and backend behavior are unchanged
by the initial export.
