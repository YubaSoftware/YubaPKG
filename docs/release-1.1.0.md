# YubaPKG 1.1.0 release notes

YubaPKG 1.1.0 completes the local registry client, deterministic dependency
resolver, and local packaging/validation workflow. Public registry hosting and
upload operations remain intentionally unimplemented.

## Highlights

- **Global deterministic resolution:** all constraints for a package name are
  combined across the transitive graph; the highest compatible non-yanked
  registry release is selected; conflicts report every constraint and
  dependency path; cycles and duplicate names from different sources are
  rejected with paths. Locked versions are reused unless an explicit update is
  requested.
- **Registry client reliability:** HTTP timeouts, bounded retries with
  exponential backoff and `Retry-After`, conditional metadata caching,
  actionable 401/403/404/timeout errors, throttled download progress, clean
  Ctrl-C cancellation, and concurrent metadata prefetch.
- **Trusted mirrors:** comma-separated mirrors via
  `YUBAPKG_REGISTRY_MIRRORS` or project/global configuration; fallback on
  primary failures without changing lockfile registry identity or digests.
- **Shared verified artifact cache:** content-addressed artifacts are shared
  across projects in the user cache (override or disable with
  `YUBAPKG_CACHE_DIR`), verified before reuse, written atomically, and safe for
  concurrent installs. Project installations coordinate with an advisory
  cross-platform lock and recover stale temporary/backup directories.
- **Package validation and reproducible packing:** `yubapkg package validate`,
  `yubapkg package pack`, and `yubapkg package publish --dry-run` validate
  metadata/files and produce deterministic `tar.gz` archives, generated schema
  1 metadata, tree/archive hashes, and a search-index entry. Real upload is
  unsupported.
- **Documentation and tests:** expanded manifest/registry references, hosting
  and mirroring guidance, a local-server registry integration suite, packaging
  tests, CLI end-to-end tests, benchmark script, and Windows/Linux/macOS CI
  coverage for supported Python versions.

## Behavior and migration guidance

- **Lockfiles:** format 3 remains current. Existing format-1 and format-2
  lockfiles are upgraded by `yubapkg package install` while preserving locked
  Git revisions and path sources where unchanged. Unsupported or malformed
  lockfiles are now rejected without modification. CI should check in
  `yuba.lock.json` and use `yubapkg package install --frozen`.
- **New lock conflicts:** if a manifest constraint no longer matches a locked
  registry release, installation fails and leaves the lock unchanged. Run
  `yubapkg package update` (or update the specific direct dependency) to
  re-resolve.
- **Manifest validation:** aliases, optional dependency fields, and
  platform-specific dependency fields are explicitly unsupported and rejected.
  Invalid `description`/`license`/`authors`/`attribution` metadata is rejected;
  `package validate` warns when license or authors are missing.
- **Caching:** local caches remain under `.yuba`. The shared artifact cache is
  enabled by default in the user cache directory; set `YUBAPKG_CACHE_DIR=""`
  to disable or point it at a shared directory in CI. Mirror/download/retry
  tuning uses `YUBAPKG_HTTP_TIMEOUT`, `YUBAPKG_HTTP_RETRIES`,
  `YUBAPKG_HTTP_BACKOFF`, `YUBAPKG_CONCURRENCY`, and `YUBAPKG_LOCK_TIMEOUT`.
- **Existing project caches:** an old cached artifact or metadata file that
  fails validation produces an explicit error; remove it with
  `yubapkg package cache clean ...` or reinstall online to replace it. Offline
  installs require complete locked artifacts in the project or shared cache.
- **Version:** package metadata now reports `1.1.0`.

## Known limitations and deferred work

- Registry upload/publishing, publisher authentication, package-name ownership,
  transfer/dispute procedures, operational deprecation/yank/moderation
  workflows, backup/restore, garbage collection, and incident response remain
  unimplemented. YubaPKG does not operate a public registry.
- Private registries, authentication/authorization, search metadata expansion,
  vulnerability/malicious-package reporting, protocol version negotiation,
  replication tooling, and signed attestations/provenance are deferred.
- Package signatures and publisher identity are not implemented; TLS origin
  trust plus SHA-256 artifact integrity is the current trust model. A
  compromised configured registry or mirror can serve tampered metadata.
- Optional/platform-specific dependency groups and aliases are explicitly
  unsupported; every declared dependency is installed on every platform.
- Artifact extraction is bounded and path-safe, but installed package code is
  not sandboxed when imported by YubaLANG.
- `publish` supports only `--dry-run`; it never uploads files.

See [registry protocol](registry.md), [manifest and resolver](manifest.md),
[hosting and mirrors](hosting.md), and [benchmarks](benchmarks.md).
