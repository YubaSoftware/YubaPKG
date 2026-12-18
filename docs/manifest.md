# Project manifest and lockfile

YubaPKG reads `yuba.json` from the current directory or its parents. A
minimal project manifest is:

```json
{
  "name": "sample",
  "version": "0.1.0",
  "entry": "main.yl",
  "yubalang": "1.3",
  "dependencies": {}
}
```

The `name`, `version`, `entry`, and `yubalang` values are required strings.
`version` must be a strict semantic version (`MAJOR.MINOR.PATCH`, optionally
with prerelease/build metadata). Package names start with a letter and may
contain letters, digits, underscores, and hyphens; Windows-reserved device
names are rejected. YubaPKG accepts YubaLANG versions `1.2` and `1.3`. New
projects target `1.3`.

Optional author metadata is validated when present:

- `description`: single-line string, at most 1000 characters.
- `license`: non-empty single-line license identifier, at most 200 characters.
- `authors`: non-empty list of non-empty single-line strings, each at most
  200 characters.
- `attribution`: non-empty string, at most 2000 characters; newlines and tabs
  are allowed for multi-line attribution text.

`yubapkg package validate` treats missing `license` or `authors` and unknown
manifest fields as warnings, and treats malformed metadata as errors.

## Dependencies

Direct path dependencies point to another directory containing a `yuba.json`:

```json
{
  "dependencies": {
    "local_math": { "path": "../local_math" }
  }
}
```

Git dependencies may be pinned to a branch, tag, or commit:

```json
{
  "dependencies": {
    "text_utils": {
      "git": "https://github.com/example/text-utils.git",
      "rev": "v1.0.0"
    }
  }
}
```

Registry dependencies declare a semantic-version requirement:

```json
{
  "dependencies": {
    "text_utils": { "registry": "^1.2.0" }
  }
}
```

Set `YUBAPKG_REGISTRY_URL` to the trusted HTTPS registry endpoint before adding
or resolving a registry dependency. Supported requirements include exact
versions, caret and tilde ranges, inequalities, and `x`/`*` wildcards.
Whitespace or commas combine constraints with AND. See the
[registry protocol reference](registry.md) for metadata format, trust,
mirrors, limits, cache, and HTTP behavior.

The dependency key must match the package's `name`. Normal installs reuse
locked resolutions; `yubapkg package update` resolves newer versions for all
direct root Git/registry dependencies and the newly resolved transitive graph
under selected updated parents, or for the selected direct dependency and its
newly resolved transitive graph. Other direct dependencies keep their locked
entries. Path dependencies follow the current contents of their directory and
are not copied into the package cache.

## Resolution behavior

YubaPKG resolves the complete direct and transitive graph deterministically
with one selected version per package name across the entire graph, even
though each package retains its nested install layout under its parent's
`.yuba/packages/<name>` directory. Registry constraints from every dependency
path are combined. New resolution selects the highest non-yanked release
compatible with YubaLANG 1.3 that satisfies all combined constraints.

- **Incompatible constraints** raise an actionable error listing every
  constraint and the dependency paths that introduced them, for example
  `app -> alpha -> shared` requiring `^1.0.0` and `app -> gamma -> shared`
  requiring `>=2.0.0`. Resolution failures do not write a lockfile.
- **Locked versions** are reused when their source is unchanged and
  `--offline`/normal install is not updating that dependency. If a locked
  version does not satisfy a new constraint, installation fails with the
  locked version, its paths, and all conflicting constraints, leaving the
  lockfile unchanged; run `yubapkg package update` to re-resolve explicitly.
- **Cycles** are rejected with the full dependency path, for example
  `Dependency cycle detected: app -> a -> b -> a`.
- **Duplicate package names from different sources** (path, Git URL, or
  registry endpoint/revision) are rejected with both dependency paths. The
  same name from the same source identity may be shared across the graph.
- **Aliases, optional dependencies, and platform-specific dependencies** are
  not supported. Manifest fields `aliases`, `optionalDependencies`,
  `optional_dependencies`, `platformDependencies`, `platform_dependencies`,
  `overrides`, and `peerDependencies` are explicitly rejected with an
  actionable error; all declared dependencies are required on every platform.
  Alias keys inside a dependency source object are also rejected because each
  source must be exactly a `path`, `git`/`rev`, or `registry` declaration.
- **YubaLANG compatibility** is checked before installation: registry
  releases must advertise `1.3`, and the downloaded artifact's manifest must
  agree with that compatibility metadata. Manifests requiring other YubaLANG
  versions are rejected.

## Lockfile

Check `yuba.lock.json` into version control along with `yuba.json`. Format 2
records path and Git dependency graphs. Format 3 adds exact registry releases,
primary registry origin, artifact URL, SHA-256 digest, deterministic
package-tree digest, and the complete nested graph. Registry dependencies
require format 3. Each dependency's own lockfile records the graph relative to
its manifest. Lockfiles are written deterministically with sorted JSON keys,
two-space indentation, and a trailing newline.

YubaLANG 1.3 imports format-3 registry packages offline, but registry
installation and updates are performed by YubaPKG. `yubapkg package check`
validates the graph and cached registry content without contacting the
registry or Git remotes.

Existing format-1 and format-2 lockfiles are upgraded to format 3 by
`yubapkg package install`, preserving previously locked Git revisions and
path source choices when sources are unchanged. An unsupported or malformed
lockfile version is rejected without modifying the file; use a YubaPKG version
that supports that lock format. Use `yubapkg package install --offline` to use
only existing locks and local caches; use `--frozen` in CI to verify without
resolution or writes.

Configure a registry through `YUBAPKG_REGISTRY_URL`, project-level
`yubapkg.config.json`, or user-level configuration. Precedence, mirror
fallback, shared artifact cache location (`YUBAPKG_CACHE_DIR`), and cache
commands are documented in the [registry reference](registry.md).
`package cache list`, `cache verify`, and `cache clean` operate only on the
current project's `.yuba` cache.

## Packaging and publishing

`yubapkg package validate` validates manifest fields, entry containment,
dependency declarations, metadata, and package files. `yubapkg package pack`
builds a reproducible archive with documented exclusions, ordering, metadata,
and hashes; `yubapkg package publish --dry-run` previews the exact files,
generated registry metadata, search entry, and artifact hash without writing or
uploading anything. See the [registry reference](registry.md#package-validation-archives-and-dry-run-publishing)
for the archive contract.

YubaPKG does not currently implement publishing upload, authentication,
private registries, package-name ownership, operational yank/deprecation
procedures, signatures, or publisher provenance. No public registry is
operated by this project. See [hosting and mirrors](hosting.md) for static
hosting and trust guidance.
