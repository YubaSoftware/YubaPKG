# Static registry protocol (schema 1)

YubaPKG's registry client uses static HTTPS metadata and immutable `tar.gz`
artifacts. No public registry service is operated by this repository;
operators may host these files on a static HTTPS origin, and community
operators may mirror them as described in [hosting and mirrors](hosting.md).

## Trust and configuration

Set `YUBAPKG_REGISTRY_URL` to the trusted primary registry base URL, for
example:

```powershell
$env:YUBAPKG_REGISTRY_URL = "https://packages.example.org"
yubapkg package add text_utils --registry "^1.2.0"
```

Set `YUBAPKG_REGISTRY_MIRRORS` to a comma-separated list of additional trusted
mirror base URLs:

```powershell
$env:YUBAPKG_REGISTRY_MIRRORS = "https://mirror-a.example.org,https://mirror-b.example.org"
```

You can store configuration in the nearest project's `yubapkg.config.json`
with `yubapkg package config registry <url>` and
`yubapkg package config mirrors <url1,url2>`, or for the current user with
`--global`. Use `--unset` to remove a key. Configuration precedence is:

1. Environment variables (`YUBAPKG_REGISTRY_URL`,
   `YUBAPKG_REGISTRY_MIRRORS`).
2. The project `yubapkg.config.json` found from the current directory upward.
3. The user config file (`%APPDATA%\YubaPKG\config.json` on Windows or
   `$XDG_CONFIG_HOME/yubapkg/config.json` on other systems, defaulting to
   `~/.config/yubapkg/config.json`).

`YUBAPKG_REGISTRY_MIRRORS=""` explicitly disables configured mirrors. The
project config contains only `registry_url` and `mirrors`; any other key is
rejected as malformed, and the file must not contain credentials. Registry and
mirror URLs must not contain credentials, a query, or a fragment. Registry,
metadata, and artifact requests require HTTPS with verified TLS except that
HTTP is accepted only for loopback hosts (`localhost`, `127.0.0.1`, `::1`) for
local test fixtures. Requests follow same-origin redirects only. The primary
registry is always required; mirrors are fallbacks when the primary request
fails. The client does not implement authentication, private registries,
signatures, publisher identity, or a public-registry hostname.

The resolved primary registry origin and artifact digest are recorded in
lockfile format 3. Mirrors are discovery/transport fallbacks: switching or
adding mirrors never changes the recorded `resolved.registry`, `artifact`, or
digest, and downloaded bytes are verified against the locked SHA-256 before
extraction. Released artifacts must be immutable. A version may be marked
`"yanked": true`; new resolution skips yanked releases, while an existing
lockfile continues to install its exact artifact. Metadata is the authority
for release state; `package outdated` reports yanked locked releases.

SHA-256 verifies that downloaded bytes match the digest in metadata; it does
not authenticate a publisher or protect against a compromised trusted
registry or mirror. The configured HTTPS origins are the trust roots in this
protocol. Signatures and publisher provenance remain deferred until a key
lifecycle, identity, revocation, and recovery model is specified.

## HTTP behavior and environment controls

| Variable | Default | Meaning |
| --- | --- | --- |
| `YUBAPKG_REGISTRY_URL` | unset | Primary trusted registry base URL. |
| `YUBAPKG_REGISTRY_MIRRORS` | unset | Comma-separated trusted mirror base URLs; empty disables. |
| `YUBAPKG_HTTP_TIMEOUT` | `15` | Socket/connect timeout in seconds, `0.01` to `300`. |
| `YUBAPKG_HTTP_RETRIES` | `3` | Retries after the initial attempt for transient failures, `0` to `10`. |
| `YUBAPKG_HTTP_BACKOFF` | `0.25` | Initial exponential backoff in seconds, `0` to `30`. |
| `YUBAPKG_CONCURRENCY` | `4` | Maximum concurrent metadata prefetches, `1` to `16`. |
| `YUBAPKG_CACHE_DIR` | platform user cache | Shared artifact cache directory; empty disables sharing. |
| `YUBAPKG_LOCK_TIMEOUT` | `60` | Seconds to wait for another process holding the project cache lock, `0.1` to `600`. |

Retryable HTTP statuses are `408`, `425`, `429`, `500`, `502`, `503`, and
`504`; network errors, timeouts, and truncated/incomplete responses are also
retried. `Retry-After` is honored when it is a non-negative number of seconds
up to 30. Other 4xx responses are reported immediately. HTTP `401` and `403`
produce an explicit authentication-is-not-supported diagnostic. `package
info`, `outdated`, and metadata fetches use conditional `If-None-Match` /
`If-Modified-Since` requests where cached headers exist. A failed refresh
does not silently replace valid cached metadata; the error tells the user that
`--offline` can use the cached copy. CLI install/update/add/remove writes
progress to stderr, including metadata/artifact activity, throttled download
percentages, and verification results. Ctrl-C cancels cleanly with exit code
130; partial downloads are never installed or cached.

## Metadata layout

The client requests one metadata document per needed package:

```text
GET /v1/packages/<URL-encoded-package-name>.json
```

Example:

```json
{
  "schema_version": 1,
  "name": "text_utils",
  "versions": {
    "1.2.3": {
      "yubalang": ["1.3"],
      "artifact": "artifacts/text_utils-1.2.3.tar.gz",
      "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
      "yanked": false
    }
  }
}
```

`name` must match the requested package. Version keys are strict
`MAJOR.MINOR.PATCH` semantic versions, including optional prerelease and build
metadata. Each release has a non-empty `yubalang` compatibility list, a
same-origin artifact URL, and a lowercase SHA-256 digest. `yanked` is optional
and defaults to false. The client currently resolves releases compatible with
YubaLANG 1.3.

Requirements support exact versions, `^` and `~` ranges, `<`, `<=`, `>`, `>=`,
`=`, and `x`/`*` wildcards. Whitespace or commas combine comparators as AND.
Prereleases are considered only when the requirement mentions a prerelease
with the candidate's same major, minor, and patch version. The resolver
selects the highest matching non-yanked version that satisfies the combined
constraints for that package name across the entire graph; see the
[manifest reference](manifest.md#resolution-behavior) for conflict and source
rules.

## Optional search index

Search-capable static registries may publish `GET /v1/search.json`:

```json
{
  "schema_version": 1,
  "packages": [
    {"name": "text_utils", "description": "Text helpers for YubaLANG"}
  ]
}
```

`description` is optional. Package names are unique case-insensitively. The
client downloads this bounded index for `yubapkg package search`, filters
case-insensitively over names and descriptions, and sorts results by name.
The index is a discovery snapshot, not release authority; package metadata
remains authoritative for `package info` and installs. Static hosts should
publish it atomically and regenerate it after metadata changes. Search
freshness depends on the host's deployment process; clients do not assume
transactional consistency between the index and per-package documents.

## Metadata cache

Project metadata is cached under `.yuba/registry/` as `<name>.json` with
response validators in `<name>.headers.json`. Entries record the primary
registry endpoint; if the configured primary changes, cached metadata from a
different endpoint is ignored. `--offline` uses cached metadata only and
reports exactly which package metadata is missing. Existing lockfile entries
for unchanged registry sources do not require metadata on a normal or offline
install; only new resolution does. `package cache clean metadata [name]`
removes this cache explicitly.

## Artifacts, caches, and limits

Artifacts are gzip-compressed tar archives whose root contains `yuba.json`
and the package entry. The manifest package name and version must match the
metadata. Archive links, special files, path traversal, absolute paths,
control characters, Windows-reserved or non-portable components, duplicate
portable paths (case-insensitive and Unicode-normalized), and malformed
archives are rejected. Extraction is staged in a temporary directory, the
manifest and entry are validated, and installation is swapped atomically with
recovery of stale temporary/backup directories after an interrupted process.

Limits are 4 MiB per metadata response, 64 MiB per artifact, 256 MiB expanded
content, and 20,000 archive entries. SHA-256 is verified before extraction.
The lockfile also records a deterministic package-tree digest; `package check`
verifies both cached artifact integrity and installed package contents without
network access.

Each project uses `.yuba/artifacts/<sha256>.tar.gz` for its local
content-addressed archive cache and `.yuba/packages/<name>` for installed
packages. A shared, verified artifact cache is enabled by default under the
user cache directory (`%LOCALAPPDATA%\YubaPKG\cache` on Windows or
`$XDG_CACHE_HOME/yubapkg`, defaulting to `~/.cache/yubapkg`, on other systems).
Set `YUBAPKG_CACHE_DIR` to override it or set it to an empty string to disable
sharing. Shared artifacts are keyed only by SHA-256, verified before use, and
written atomically and best-effort so a read-only cache does not break
installs. Only immutable artifacts are shared; metadata remains per project.
A corrupted shared or local cached artifact fails verification with an
actionable error rather than being used; a corrupted shared file can be
replaced from a trusted registry on a normal online install. Concurrent
installs of the same project coordinate with an advisory cross-platform lock
at `.yuba/.cache.lock` and atomic replacements; concurrent projects share
artifacts safely through atomic content-addressed writes.

`yubapkg package install --offline` requires a lockfile and cached artifacts for
every locked registry dependency. Resolving a new package while offline also
requires cached metadata. `--frozen` verifies the current lock and installation
without resolving, downloading, or writing.

Package archives execute with the permissions of the YubaLANG process when
imported; neither YubaPKG nor YubaLANG sandboxes dependencies.

`yubapkg package cache list` and `cache verify` inspect the project-local
cache. `cache clean metadata [name]`, `cache clean artifacts [sha256]`, and
`cache clean packages [name]` remove only the explicitly selected cache
category (or one named item); omitting the target clears that category.
Cleaning does not remove manifests, lockfiles, or project files, and the
shared user cache is never mutated by these commands. `package tree` reads the
lockfile. `package outdated` reports only registry releases satisfying each
locked requirement; `--offline` uses cached metadata. It never changes the
lockfile. Path and Git dependencies are not compared for outdated status.

## Package validation, archives, and dry-run publishing

Package authors can validate and build deterministic archives locally:

```powershell
yubapkg package validate
yubapkg package pack
yubapkg package pack --output dist\text_utils-1.2.3.tar.gz
yubapkg package publish --dry-run
```

`validate` checks manifest fields, package name, semantic version, entry file
containment, YubaLANG compatibility, dependency declarations, optional
`description`/`license`/`authors`/`attribution` metadata, and package file
portability/safety. Missing license or authors and unrecognized manifest
fields are warnings; validation errors exit with status 1.

`pack` produces a reproducible gzip-compressed tar archive (default
`dist/<name>-<version>.tar.gz`). Included files are the working tree's regular
files except `.yuba/` and `.git/` directories anywhere, any `yuba.lock.json`,
and the exact output path. Symbolic links, special files, path traversal,
absolute paths, backslashes, control characters, Windows-reserved names,
trailing dots/spaces, and case/Unicode-normalization collisions are rejected.
Files are sorted by UTF-8 path bytes and written as POSIX paths with mode
`0644`, uid/gid `0`, empty user/group names, mtime `0`, tar PAX format, and
gzip mtime `0`/empty filename, so identical contents produce identical bytes
and SHA-256 hashes. `pack` refuses to overwrite the manifest or entry file.
`publish --dry-run` reports the exact included files with per-file hashes,
deterministic archive/tree SHA-256 hashes, the generated schema-1 metadata
document, and the search-index entry without writing files or uploading
anything. Real registry upload and authentication are not implemented.

## Hosting, mirrors, and community operation

An operator can serve the static metadata and artifact layout over HTTPS from
any static host with valid TLS and immutable artifact storage. See
[hosting and mirrors](hosting.md) for the required layout, atomic publication
and mirroring guidance, trust expectations, and operational responsibilities.
YubaPKG does not operate or endorse a public registry and does not provide
upload authentication, package-name ownership, moderation, backup/restore, or
incident response procedures. Signatures and publisher provenance remain
unimplemented. Registry protocol version negotiation, private registries, and
vulnerability reporting are future work.
