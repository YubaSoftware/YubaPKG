# YubaPKG

YubaPKG is the standalone package manager for YubaLANG projects. It is built
as a separate tool so package resolution, registry access, validation, and
publishing workflows can evolve independently from the language runtime.

## Current status

Version 1.1.0 supports project initialization and deterministic recursive
path, Git, and static registry dependencies. Registry resolution combines
constraints globally across the dependency graph, reports conflicts with full
dependency paths, reuses locked choices, and records immutable releases with
SHA-256 and package-tree hashes in lockfile format 3. The registry client
supports conditional metadata caching, bounded retries/timeouts, progress and
cancellation, trusted mirror fallback, and a verified shared artifact cache
with concurrent-install safety. YubaPKG accepts YubaLANG 1.2 and 1.3
manifests, and YubaLANG 1.3 can import installed registry packages offline.

The client consumes the static protocol described in
[the registry reference](docs/registry.md). This repository does not operate a
public registry. Search uses the optional static search index. Package
validation, reproducible local packing, and publish dry runs are implemented;
registry upload, authentication, package-name ownership, private registries,
signatures, and publisher provenance are not. See
[hosting and mirrors](docs/hosting.md) for static hosting guidance and the
[1.1.0 release notes](docs/release-1.1.0.md) for changes and limitations.

## Run from a checkout

Requires Python 3.10 or later. Git is required for Git dependencies.

```powershell
python -m pip install -e .
yubapkg package init
yubapkg package add helpers --path ..\helpers
yubapkg package install
yubapkg package check
yubapkg package tree
yubapkg package cache list
```

For a registry dependency, configure the trusted HTTPS endpoint first:

```powershell
$env:YUBAPKG_REGISTRY_URL = "https://packages.example.org"
$env:YUBAPKG_REGISTRY_MIRRORS = "https://mirror.example.org"  # optional trusted fallback
yubapkg package add helpers --registry "^1.2.0"
yubapkg package install --offline
yubapkg package install --frozen
yubapkg package search helpers
yubapkg package info helpers
yubapkg package outdated
```

`--offline` uses locked resolutions, cached metadata, and cached artifacts
only. `--frozen` verifies the current lock and install without changing them.
Instead of environment variables, use
`yubapkg package config registry https://packages.example.org` and
`yubapkg package config mirrors https://mirror.example.org` for project-local
configuration, or add `--global` for user-level configuration. The verified
artifact cache is shared across projects under the user cache directory; set
`YUBAPKG_CACHE_DIR` to override it or `YUBAPKG_CACHE_DIR=""` to disable
sharing.

Validate and build a deterministic package archive locally before publishing
manually through your own static host:

```powershell
yubapkg package validate
yubapkg package pack --output dist\helpers-1.2.0.tar.gz
yubapkg package publish --dry-run
```

`pack` produces reproducible bytes and hashes; `publish --dry-run` previews the
files, generated registry metadata, search entry, and artifact hash without
writing or uploading anything. Real registry publishing is not implemented.

The package can also be run without installing the console command:

```powershell
python -m pkg package --help
```

Use `yubapkg package init` to create a project, then run package commands from
the project directory or one of its subdirectories.

See [the manifest and resolver reference](docs/manifest.md),
[the registry protocol reference](docs/registry.md),
[hosting and mirrors](docs/hosting.md), [benchmarks](docs/benchmarks.md), and
[1.1.0 release notes](docs/release-1.1.0.md).

## License

YubaPKG is available under the custom [Yuba Non-Commercial Software
License](LICENSE). It permits copying, modification, and redistribution for
non-commercial purposes with attribution. Commercial use requires prior
written permission. This is a source-available license, not an OSI-approved
open-source license.
