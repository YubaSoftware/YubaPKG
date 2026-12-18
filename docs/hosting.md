# Hosting and mirroring a static registry

YubaPKG clients consume static HTTPS files described in the
[registry protocol reference](registry.md). Any community member or
organization can host or mirror a registry with a static file host, object
storage bucket, or web server; YubaPKG does not operate a public registry
service and does not endorse a particular host. Hosting, TLS certificates,
availability, moderation, backups, incident response, and legal obligations
belong to the operator.

## Required file layout

Serve these paths from the HTTPS origin configured as
`YUBAPKG_REGISTRY_URL` (or a trusted mirror in `YUBAPKG_REGISTRY_MIRRORS`):

```text
/v1/packages/<package-name>.json       schema-1 package metadata
/artifacts/<name>-<version>.tar.gz     immutable package archive
/v1/search.json                        optional search snapshot
```

`package publish --dry-run` prints the exact archive contents, SHA-256,
generated package metadata, and search-entry description for a package, but
does not upload anything. A host or release pipeline must place the archive
and metadata itself. Keep these rules:

- Use a trusted TLS certificate for the exact hostname. Plain HTTP is accepted
  by clients only for loopback test fixtures.
- Do not require authentication or embed credentials in URLs; this protocol
  has no authentication. A host may be private only by network-level access
  controls outside YubaPKG.
- Do not use URL query strings, fragments, or cross-origin redirects for
  metadata or artifact URLs. Serve `404` for unknown packages/releases and
  same-origin paths only.
- Treat every published `(package, version)` archive as immutable forever.
  Never replace bytes at an existing artifact URL. Publish an archive before
  publishing metadata that references its hash, and update metadata atomically.
- Mark a compromised or withdrawn release with `"yanked": true` in its
  metadata release object rather than deleting or rewriting the artifact.
  Existing lockfiles keep installing the locked bytes; new resolution skips
  yanked releases. Removing a release object does not erase clients' locked
  entries and may make `outdated` report the release as missing.
- Metadata responses should set `ETag` and/or `Last-Modified`. Conditional
  requests reduce bandwidth and let clients report whether cache is fresh.
  Immutable artifact paths may use long-lived cache headers; metadata should
  be revalidated because yanked flags and new versions change it.
- Return `429` or `503` with an optional numeric `Retry-After` header under
  load so clients apply bounded backoff. Keep responses within protocol limits:
  4 MiB metadata, 64 MiB archive, 256 MiB expanded content, 20,000 entries.
- Publish `/v1/search.json` atomically when offering search, and regenerate it
  after metadata changes. It is a discovery snapshot; package metadata remains
  authoritative for installs and `package info`.

## How clients choose trusted sources

Clients resolve configuration with this precedence: environment variables,
then the nearest project `yubapkg.config.json`, then the user config file.
The primary registry URL is required; mirrors are optional fallbacks tried in
order after the primary fails. A mirror is only used if the operator explicitly
configures it as trusted. Artifacts fetched from a mirror are still verified
against the locked SHA-256, but HTTP origin trust rests on TLS and the
operator's judgment—mirrors are not independent signatures.

Lockfiles record the primary registry origin, artifact path, SHA-256, and
package-tree hash. Adding, removing, or reordering mirrors does not change
lockfile identity or re-lock existing projects. All clients and mirrors must
serve identical metadata and artifact bytes for the same pinned release;
clients reject digest mismatches rather than substituting a mirror's copy.

Configuration examples:

```powershell
# Project-local primary registry
yubapkg package config registry https://packages.example.org

# User-level trusted mirrors
yubapkg package config mirrors https://mirror-a.example.org,https://mirror-b.example.org --global

# CI can override both without editing project files
$env:YUBAPKG_REGISTRY_URL = "https://packages.example.org"
$env:YUBAPKG_REGISTRY_MIRRORS = ""
yubapkg package install --frozen
```

## Mirroring a registry

A mirror can be a static copy of another trusted registry. Copy metadata,
artifacts, and the optional search index without modifying bytes; verify every
artifact's SHA-256 against the source metadata and keep metadata references
same-origin relative to the mirror. Mirror updates should be atomic and should
never delete or overwrite an existing immutable artifact. If promoting a
mirror to primary, existing lockfiles still name the original primary origin,
so clients use the original origin for identity checks; re-locking is an
explicit user action. Operators who want independent trust control should run
their own TLS endpoint and review mirrored content rather than treating a
mirror as an implicit trust delegation.

## Operational limits in YubaPKG 1.1.0

YubaPKG does not provide a registry hosting executable, upload API, publisher
authentication, package-name ownership or transfer, moderation queues,
backup/restore tooling, garbage collection, vulnerability reporting, signed
attestations, or protocol version negotiation. A static host can serve the
protocol, but public registration and shared namespace governance must be
defined by the operating community before relying on a public service.
Package code is not sandboxed when imported by YubaLANG.
