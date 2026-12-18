"""Project manifests, dependency resolution, locking, and installation."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

MANIFEST_NAME = "yuba.json"
LOCK_NAME = "yuba.lock.json"
LOCK_VERSION = 3
SUPPORTED_LOCK_VERSIONS = frozenset({1, 2, LOCK_VERSION})
SUPPORTED_YUBALANG_VERSIONS = frozenset({"1.2", "1.3"})
SUPPORTED_YUBALANG = "1.3"
PACKAGE_CACHE = Path(".yuba") / "packages"
_PACKAGE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*\Z")
_COMMIT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_UNSUPPORTED_MANIFEST_FIELDS = frozenset(
    {
        "aliases",
        "optionalDependencies",
        "optional_dependencies",
        "overrides",
        "peerDependencies",
        "platformDependencies",
        "platform_dependencies",
    }
)
_WINDOWS_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{number}" for number in range(1, 10)),
    *(f"lpt{number}" for number in range(1, 10)),
}


class PackageError(ValueError):
    """An actionable project or dependency error."""


def find_project_root(path: Path) -> Path | None:
    path = path.resolve()
    if path.is_file():
        path = path.parent
    for candidate in (path, *path.parents):
        if (candidate / MANIFEST_NAME).is_file():
            return candidate
    return None


def _validate_name(name: Any) -> None:
    if (
        not isinstance(name, str)
        or not _PACKAGE_NAME.fullmatch(name)
        or name.casefold() in _WINDOWS_RESERVED_NAMES
    ):
        raise PackageError(
            f"Invalid package name '{name}'; use a letter followed by letters, "
            "digits, underscores, or hyphens, excluding reserved Windows names."
        )


def _validate_source(name: str, source: Any) -> None:
    if not isinstance(source, dict):
        raise PackageError(
            f"Dependency '{name}' must specify a path, Git, or registry source."
        )
    if set(source) == {"path"}:
        if (
            not isinstance(source["path"], str)
            or not source["path"]
            or any(ord(char) < 32 or ord(char) == 127 for char in source["path"])
        ):
            raise PackageError(f"Dependency '{name}' has an invalid path source.")
        return
    if set(source) in ({"git"}, {"git", "rev"}):
        if (
            not isinstance(source["git"], str)
            or not source["git"]
            or any(ord(char) < 32 or ord(char) == 127 for char in source["git"])
        ):
            raise PackageError(f"Dependency '{name}' has an invalid Git URL.")
        if "rev" in source and (
            not isinstance(source["rev"], str)
            or not source["rev"]
            or any(ord(char) < 32 or ord(char) == 127 for char in source["rev"])
        ):
            raise PackageError(f"Dependency '{name}' has an invalid Git revision.")
        return
    if set(source) == {"registry"}:
        from .semver import validate_requirement

        try:
            validate_requirement(source["registry"])
        except (TypeError, ValueError) as error:
            raise PackageError(
                f"Dependency '{name}' has an invalid registry version requirement: {error}"
            ) from error
        return
    raise PackageError(
        f"Dependency '{name}' must specify either {{'path': ...}} "
        "{{'git': ..., 'rev': ...}}, or {{'registry': <version-range>}}."
    )


def _validate_optional_metadata(data: dict[str, Any], path: Path) -> None:
    if "description" in data:
        description = data["description"]
        if (
            not isinstance(description, str)
            or len(description) > 1000
            or any(ord(char) < 32 or ord(char) == 127 for char in description)
        ):
            raise PackageError(
                f"Manifest '{path}' field 'description' must be a single-line string "
                "of at most 1000 printable characters."
            )
    if "license" in data:
        license_id = data["license"]
        if (
            not isinstance(license_id, str)
            or not license_id
            or len(license_id) > 200
            or any(ord(char) < 32 or ord(char) == 127 for char in license_id)
        ):
            raise PackageError(
                f"Manifest '{path}' field 'license' must be a non-empty single-line "
                "license identifier."
            )
    if "authors" in data:
        authors = data["authors"]
        if (
            not isinstance(authors, list)
            or not authors
            or any(
                not isinstance(author, str)
                or not author
                or len(author) > 200
                or any(ord(char) < 32 or ord(char) == 127 for char in author)
                for author in authors
            )
        ):
            raise PackageError(
                f"Manifest '{path}' field 'authors' must be a non-empty list of "
                "single-line strings."
            )
    if "attribution" in data:
        attribution = data["attribution"]
        if (
            not isinstance(attribution, str)
            or not attribution
            or len(attribution) > 2000
            or any(
                ord(char) < 32 and char not in "\n\t" or ord(char) == 127
                for char in attribution
            )
        ):
            raise PackageError(
                f"Manifest '{path}' field 'attribution' must be a non-empty string "
                "of at most 2000 characters."
            )


def read_manifest(root: Path) -> dict[str, Any]:
    path = root / MANIFEST_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise PackageError(f"Cannot read manifest '{path}': {error}") from error
    except UnicodeError as error:
        raise PackageError(f"Manifest '{path}' is not valid UTF-8: {error}") from error
    except json.JSONDecodeError as error:
        raise PackageError(
            f"Invalid JSON in '{path}' at line {error.lineno}, column {error.colno}: "
            f"{error.msg}"
        ) from error
    if not isinstance(data, dict):
        raise PackageError(f"Manifest '{path}' must contain a JSON object.")
    for field in ("name", "version", "entry", "yubalang"):
        if not isinstance(data.get(field), str) or not data[field]:
            raise PackageError(f"Manifest '{path}' requires a non-empty '{field}' string.")
    _validate_name(data["name"])
    from .semver import Version

    try:
        Version.parse(data["version"])
    except ValueError as error:
        raise PackageError(
            f"Manifest '{path}' has an invalid version '{data['version']}': {error}"
        ) from error
    if data["yubalang"] not in SUPPORTED_YUBALANG_VERSIONS:
        raise PackageError(
            f"Manifest '{path}' requires YubaLANG {data['yubalang']}; "
            "this runtime supports 1.2 and 1.3."
        )
    for field in sorted(_UNSUPPORTED_MANIFEST_FIELDS & set(data)):
        raise PackageError(
            f"Manifest '{path}' declares unsupported field '{field}'; YubaPKG "
            "supports path, Git, and registry dependencies only."
        )
    _validate_optional_metadata(data, path)
    dependencies = data.setdefault("dependencies", {})
    if not isinstance(dependencies, dict):
        raise PackageError(f"Manifest '{path}' field 'dependencies' must be an object.")
    portable_names: set[str] = set()
    for name, source in dependencies.items():
        _validate_name(name)
        if name.casefold() in portable_names:
            raise PackageError(
                f"Manifest '{path}' contains dependency names that collide "
                "on case-insensitive filesystems."
            )
        portable_names.add(name.casefold())
        _validate_source(name, source)
    return data


def _read_existing_lock(root: Path) -> dict[str, Any]:
    path = root / LOCK_NAME
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except UnicodeError as error:
        raise PackageError(f"Lockfile '{path}' is not valid UTF-8: {error}") from error
    except json.JSONDecodeError as error:
        raise PackageError(
            f"Invalid JSON in '{path}' at line {error.lineno}, column {error.colno}: "
            f"{error.msg}"
        ) from error
    except OSError as error:
        raise PackageError(f"Cannot read lockfile '{path}': {error}") from error
    if not isinstance(lock, dict):
        raise PackageError(f"Lockfile '{path}' must contain a JSON object.")
    lock_version = lock.get("lock_version")
    if (
        not isinstance(lock_version, int)
        or isinstance(lock_version, bool)
        or lock_version not in SUPPORTED_LOCK_VERSIONS
    ):
        raise PackageError(
            f"Unsupported or malformed lockfile '{path}'; it was left unchanged. "
            "Install with a YubaPKG version that supports this lockfile format."
        )
    dependencies = lock.get("dependencies")
    if not isinstance(dependencies, dict):
        raise PackageError(f"Lockfile '{path}' has an invalid dependencies object.")
    return lock


def read_lockfile(root: Path) -> dict[str, Any]:
    path = root / LOCK_NAME
    lock = _read_existing_lock(root)
    if (
        not isinstance(lock.get("lock_version"), int)
        or isinstance(lock.get("lock_version"), bool)
        or lock.get("lock_version") not in SUPPORTED_LOCK_VERSIONS
        or not isinstance(lock.get("dependencies"), dict)
    ):
        raise PackageError(
            f"Unsupported or malformed lockfile '{path}'; run 'yubapkg package install'."
        )
    return lock


def _write_json(path: Path, data: dict[str, Any]) -> None:
    temporary_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as output:
            temporary_path = Path(output.name)
            json.dump(data, output, indent=2, sort_keys=True)
            output.write("\n")
        os.replace(temporary_path, path)
    except OSError as error:
        raise PackageError(f"Cannot write '{path}': {error}") from error
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _git(root: Path, *arguments: str) -> str:
    try:
        result = subprocess.run(
            ["git", *arguments],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as error:
        raise PackageError(f"Cannot run Git: {error}") from error
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise PackageError(f"Git {' '.join(arguments)} failed: {detail}")
    return result.stdout.strip()


def _resolve_git_revision(url: str, requested: str | None, root: Path) -> str:
    reference = requested or "HEAD"
    result = _git(root, "ls-remote", url, reference, f"{reference}^{{}}")
    revisions = [
        line.split() for line in result.splitlines() if len(line.split()) == 2
    ]
    peeled = [revision for revision, ref in revisions if ref.endswith("^{}")]
    matching = [revision for revision, _ in revisions]
    revision = (peeled or matching or [None])[0]
    if revision is None:
        raise PackageError(f"Git source '{url}' has no revision matching '{reference}'.")
    if not _COMMIT_ID.fullmatch(revision):
        raise PackageError(f"Git source '{url}' returned an invalid commit ID.")
    return revision


class _Node:
    __slots__ = ("root", "manifest", "dependencies", "children")

    def __init__(self, root: Path, manifest: dict[str, Any]) -> None:
        self.root = root
        self.manifest = manifest
        self.dependencies: dict[str, Any] = {}
        self.children: dict[str, _Node] = {}


def _valid_registry_resolution(resolved: Any) -> bool:
    return (
        isinstance(resolved, dict)
        and isinstance(resolved.get("version"), str)
        and isinstance(resolved.get("registry"), str)
        and isinstance(resolved.get("artifact"), str)
        and isinstance(resolved.get("sha256"), str)
        and bool(_SHA256.fullmatch(resolved["sha256"]))
        and (
            "tree_sha256" not in resolved
            or (
                isinstance(resolved["tree_sha256"], str)
                and bool(_SHA256.fullmatch(resolved["tree_sha256"]))
            )
        )
    )


def _can_reuse_entry(
    source: dict[str, Any],
    old_entry: Any,
    update: bool,
) -> dict[str, Any] | None:
    if update or not isinstance(old_entry, dict):
        return None
    if old_entry.get("source") != source:
        return None
    resolved = old_entry.get("resolved")
    if not isinstance(resolved, dict):
        return None
    if "registry" in source:
        if not _valid_registry_resolution(resolved):
            return None
        from .semver import Version

        try:
            Version.parse(resolved["version"])
        except ValueError:
            return None
        return resolved
    if "path" in source:
        return resolved if isinstance(resolved.get("path"), str) else None
    revision = resolved.get("rev")
    if isinstance(revision, str) and _COMMIT_ID.fullmatch(revision):
        return resolved
    return None


class _Resolver:
    def __init__(
        self,
        project_root: Path,
        update: bool | set[str],
        offline: bool,
        progress: Callable[[str], None] | None,
    ) -> None:
        self.project_root = project_root
        self.update = update
        self.offline = offline
        self.progress = progress
        self.metadata_cache: dict[str, dict[str, Any]] = {}
        self.metadata_failures: dict[str, PackageError] = {}
        self.git_revisions: dict[tuple[str, str | None], str] = {}
        self.endpoint: str | None = None
        self.mirrors: list[str] | None = None
        self.chosen: dict[str, str] = {}
        self._reset_pass()

    def _reset_pass(self) -> None:
        self.constraints: dict[str, list[tuple[str, str]]] = {}
        self.occurrences: list[dict[str, Any]] = []
        self.locked_prefs: dict[str, list[tuple[str, str]]] = {}
        self.sources: dict[str, tuple[tuple[Any, ...], str, str]] = {}
        self.registry_names: set[str] = set()

    def _report(self, message: str) -> None:
        if self.progress is not None:
            self.progress(message)

    def _get_endpoint(self) -> str:
        if self.endpoint is None:
            from .registry import registry_url

            self.endpoint = registry_url(root=self.project_root)
        return self.endpoint

    def _get_mirrors(self) -> list[str]:
        if self.mirrors is None:
            from .registry import registry_mirrors

            self.mirrors = registry_mirrors(self.project_root)
        return self.mirrors

    def _fetch_metadata(self, name: str) -> dict[str, Any]:
        if name in self.metadata_failures:
            raise self.metadata_failures[name]
        if name not in self.metadata_cache:
            from .registry import fetch_metadata

            self._report(f"Fetching metadata for '{name}'")
            self.metadata_cache[name] = fetch_metadata(
                self.project_root,
                name,
                self._get_endpoint(),
                self.offline,
                mirrors=self._get_mirrors(),
            )
        return self.metadata_cache[name]

    def _prefetch_metadata(
        self,
        manifest: dict[str, Any],
        old_dependencies: dict[str, Any],
        allow_update: bool,
    ) -> None:
        from .registry import prefetch_metadata

        names: list[str] = []
        for name in sorted(manifest["dependencies"]):
            source = manifest["dependencies"][name]
            if "registry" not in source:
                continue
            old_entry = old_dependencies.get(name)
            if _can_reuse_entry(
                source, old_entry, allow_update and self._is_updated(name)
            ):
                continue
            if name not in self.metadata_cache and name not in self.metadata_failures:
                names.append(name)
        if not names:
            return
        for name in names:
            self._report(f"Fetching metadata for '{name}'")
        results = prefetch_metadata(
            self.project_root,
            names,
            self._get_endpoint(),
            self.offline,
            self._get_mirrors(),
        )
        for name, result in results.items():
            if isinstance(result, PackageError):
                self.metadata_failures[name] = result
            else:
                self.metadata_cache[name] = result

    def _is_updated(self, name: str) -> bool:
        return self.update is True or (
            isinstance(self.update, set) and name in self.update
        )

    def _add_constraint(self, name: str, requirement: str, dep_path: str) -> None:
        self.constraints.setdefault(name, []).append((requirement, dep_path))

    def _record_source(
        self,
        name: str,
        package_root: Path,
        source: dict[str, Any],
        resolved: dict[str, Any],
        dep_path: str,
    ) -> Path:
        if "path" in source:
            body_root = (package_root / resolved["path"]).resolve()
            identity: tuple[Any, ...] = ("path", str(body_root))
            display = f"path '{source['path']}'"
        elif "registry" in source:
            body_root = package_root
            identity = ("registry", resolved["registry"])
            display = f"registry '{resolved['registry']}'"
        else:
            body_root = package_root
            identity = ("git", source["git"], resolved["rev"])
            display = f"git '{source['git']}' at {resolved['rev'][:12]}"
        previous = self.sources.get(name)
        if previous is not None and previous[0] != identity:
            raise PackageError(
                f"Package '{name}' is required from different sources: "
                f"{previous[1]} (via {previous[2]}) and {display} (via {dep_path}). "
                "Use a single source for each package name."
            )
        if previous is None:
            self.sources[name] = (identity, display, dep_path)
        return body_root

    @staticmethod
    def _constraint_details(constraints: list[tuple[str, str]]) -> str:
        seen: set[tuple[str, str]] = set()
        details: list[str] = []
        for requirement, path in constraints:
            key = (requirement, path)
            if key not in seen:
                seen.add(key)
                details.append(f"'{requirement}' (via {path})")
        return "; ".join(details) if details else "(no constraints)"

    def _raise_conflict(
        self,
        name: str,
        constraints: list[tuple[str, str]],
        metadata: dict[str, Any] | None,
    ) -> None:
        details = self._constraint_details(constraints)
        available = ""
        if metadata is not None:
            from .semver import Version

            versions = sorted(
                metadata["versions"], key=Version.parse, reverse=True
            )
            if versions:
                available = f" Available versions: {', '.join(versions)}."
        raise PackageError(
            f"No non-yanked registry release of '{name}' supports YubaLANG 1.3 "
            f"and satisfies all constraints: {details}.{available}"
        )

    @staticmethod
    def _best_version(
        metadata: dict[str, Any],
        constraints: list[tuple[str, str]],
    ) -> str | None:
        from .semver import Version, satisfies

        candidates = sorted(
            (
                (Version.parse(version), version)
                for version in metadata["versions"]
            ),
            key=lambda item: (item[0], item[1]),
            reverse=True,
        )
        for parsed, key in candidates:
            release = metadata["versions"][key]
            if release.get("yanked", False):
                continue
            if "1.3" not in release["yubalang"]:
                continue
            if all(satisfies(parsed, requirement) for requirement, _ in constraints):
                return key
        return None

    def _choose_for_pass(
        self,
        name: str,
        metadata: dict[str, Any],
        constraints: list[tuple[str, str]],
    ) -> str:
        from .semver import Version, satisfies

        hint = self.chosen.get(name)
        if hint is not None:
            release = metadata["versions"].get(hint)
            if (
                isinstance(release, dict)
                and "1.3" in release["yubalang"]
                and all(
                    satisfies(Version.parse(hint), requirement)
                    for requirement, _ in constraints
                )
            ):
                return hint
        selected = self._best_version(metadata, constraints)
        if selected is None:
            self._raise_conflict(name, constraints, metadata)
        assert selected is not None
        return selected

    def run(self) -> dict[str, Any]:
        for _attempt in range(64):
            self._reset_pass()
            root_manifest = read_manifest(self.project_root)
            old_lock = _read_existing_lock(self.project_root)
            old_dependencies = old_lock.get("dependencies")
            if not isinstance(old_dependencies, dict):
                old_dependencies = {}
            root_node = self._resolve_node(
                self.project_root,
                root_manifest,
                old_dependencies,
                (),
                (root_manifest["name"],),
                True,
            )
            if self._finalize_pass():
                continue
            self._commit(root_node)
            return {
                "lock_version": LOCK_VERSION,
                "dependencies": root_node.dependencies,
            }
        raise PackageError(
            "Dependency resolution did not converge after 64 passes; the registry "
            "constraints or release dependency metadata may be contradictory."
        )

    def _resolve_node(
        self,
        package_root: Path,
        manifest: dict[str, Any],
        old_dependencies: dict[str, Any],
        ancestry: tuple[str, ...],
        path_names: tuple[str, ...],
        allow_update: bool,
    ) -> _Node:
        package_name = manifest["name"]
        if package_name in ancestry:
            cycle = " -> ".join((*ancestry, package_name))
            raise PackageError(f"Dependency cycle detected: {cycle}.")
        self._prefetch_metadata(manifest, old_dependencies, allow_update)
        node = _Node(package_root, manifest)
        for name in sorted(manifest["dependencies"]):
            source = manifest["dependencies"][name]
            dep_path = " -> ".join((*path_names, name))
            old_entry = old_dependencies.get(name)
            update_this = allow_update and self._is_updated(name)
            resolved = _can_reuse_entry(source, old_entry, update_this)
            reused = resolved is not None

            if "registry" in source:
                requirement = source["registry"]
                self._add_constraint(name, requirement, dep_path)
                self.registry_names.add(name)
                if resolved is None:
                    metadata = self._fetch_metadata(name)
                    version = self._choose_for_pass(
                        name, metadata, self.constraints[name]
                    )
                    release = metadata["versions"][version]
                    resolved = {
                        "version": version,
                        "registry": self._get_endpoint(),
                        "artifact": release["artifact"],
                        "sha256": release["sha256"],
                    }
                    self.occurrences.append(
                        {"name": name, "version": version, "path": dep_path}
                    )
                    child_old: dict[str, Any] = {}
                else:
                    version = resolved["version"]
                    self.locked_prefs.setdefault(name, []).append((version, dep_path))
                    self.occurrences.append(
                        {
                            "name": name,
                            "version": version,
                            "path": dep_path,
                            "locked": True,
                        }
                    )
                    child_dependencies = old_entry.get("dependencies")
                    child_old = (
                        child_dependencies
                        if isinstance(child_dependencies, dict)
                        else {}
                    )
                self._record_source(name, package_root, source, resolved, dep_path)
                from .registry import install_archive, tree_sha256

                self._report(f"Installing registry package '{name}@{version}'")
                body_root = install_archive(
                    package_root,
                    name,
                    version,
                    resolved,
                    self.offline,
                    progress=self._report if self.progress is not None else None,
                    mirrors=self._get_mirrors(),
                )
                resolved["tree_sha256"] = tree_sha256(body_root)
            elif "path" in source:
                if resolved is None:
                    resolved = {"path": Path(source["path"]).as_posix()}
                body_root = self._record_source(
                    name, package_root, source, resolved, dep_path
                )
                if not body_root.is_dir():
                    raise PackageError(
                        f"Path dependency '{name}' does not exist: {body_root}"
                    )
                if not (body_root / MANIFEST_NAME).is_file():
                    raise PackageError(
                        f"Path dependency '{name}' has no {MANIFEST_NAME}: {body_root}"
                    )
                child_dependencies = (
                    old_entry.get("dependencies") if isinstance(old_entry, dict) else None
                )
                if reused and isinstance(child_dependencies, dict):
                    child_old = child_dependencies
                else:
                    existing = _read_existing_lock(body_root).get("dependencies")
                    child_old = existing if isinstance(existing, dict) else {}
                resolved = {"path": Path(source["path"]).as_posix()}
            else:
                if resolved is None:
                    if self.offline:
                        raise PackageError(
                            f"Git dependency '{name}' has no matching locked revision "
                            "for offline resolution."
                        )
                    cache_key = (source["git"], source.get("rev"))
                    if cache_key not in self.git_revisions:
                        self._report(f"Resolving Git revision for '{name}'")
                        self.git_revisions[cache_key] = _resolve_git_revision(
                            source["git"], source.get("rev"), package_root
                        )
                    resolved = {"rev": self.git_revisions[cache_key]}
                body_root = self._record_source(
                    name, package_root, source, resolved, dep_path
                )
                self._report(f"Checking out Git dependency '{name}'")
                body_root = _install_git(
                    package_root, name, source["git"], resolved["rev"], self.offline
                )
                child_dependencies = (
                    old_entry.get("dependencies") if isinstance(old_entry, dict) else None
                )
                if reused and isinstance(child_dependencies, dict):
                    child_old = child_dependencies
                else:
                    existing = _read_existing_lock(body_root).get("dependencies")
                    child_old = existing if isinstance(existing, dict) else {}

            _validate_dependency(package_root, name, body_root)
            child_manifest = read_manifest(body_root)
            if "registry" in source and child_manifest["yubalang"] != "1.3":
                raise PackageError(
                    f"Registry release '{name}@{resolved['version']}' metadata claims "
                    "YubaLANG 1.3 compatibility, but its artifact requires YubaLANG "
                    f"{child_manifest['yubalang']}."
                )
            child_node = self._resolve_node(
                body_root,
                child_manifest,
                child_old,
                (*ancestry, package_name),
                (*path_names, name),
                False,
            )
            node.dependencies[name] = {
                "source": source,
                "resolved": resolved,
                "package": {
                    field: child_manifest[field]
                    for field in ("name", "version", "entry", "yubalang")
                },
                "dependencies": child_node.dependencies,
            }
            node.children[name] = child_node
        return node

    def _finalize_pass(self) -> bool:
        from .semver import Version, satisfies

        mismatches: dict[str, str] = {}
        for name in sorted(self.registry_names):
            constraints = self.constraints.get(name, [])
            locked = self.locked_prefs.get(name, [])
            if locked:
                versions = sorted({version for version, _ in locked})
                if len(versions) > 1:
                    details = "; ".join(
                        f"{version} (via {path})" for version, path in locked
                    )
                    raise PackageError(
                        f"Package '{name}' has conflicting locked versions: {details}. "
                        "Run 'yubapkg package update' to re-resolve dependencies."
                    )
                desired = versions[0]
                failing = [
                    (requirement, path)
                    for requirement, path in constraints
                    if not satisfies(Version.parse(desired), requirement)
                ]
                if failing:
                    details = self._constraint_details(constraints)
                    lock_paths = ", ".join(sorted({path for _, path in locked}))
                    raise PackageError(
                        f"Locked registry release '{name}@{desired}' (via {lock_paths}) "
                        f"does not satisfy all constraints: {details}. Run "
                        "'yubapkg package update' to re-resolve dependencies."
                    )
            else:
                metadata = self._fetch_metadata(name)
                selected = self._best_version(metadata, constraints)
                if selected is None:
                    self._raise_conflict(name, constraints, metadata)
                assert selected is not None
                desired = selected
            for occurrence in self.occurrences:
                if occurrence["name"] == name and occurrence["version"] != desired:
                    mismatches[name] = desired
        if mismatches:
            self.chosen.update(mismatches)
            return True
        return False

    def _commit(self, node: _Node) -> None:
        for name in sorted(node.children):
            self._commit(node.children[name])
        _write_json(
            node.root / LOCK_NAME,
            {"lock_version": LOCK_VERSION, "dependencies": node.dependencies},
        )


def _install_git(
    root: Path,
    name: str,
    url: str,
    revision: str,
    offline: bool = False,
) -> Path:
    if not _COMMIT_ID.fullmatch(revision):
        raise PackageError(f"Lockfile has an invalid Git revision for '{name}'.")
    destination = root / PACKAGE_CACHE / name
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise PackageError(f"Cannot create package cache '{destination.parent}': {error}") from error
    if (destination / ".git").is_dir():
        origin = _git(destination, "remote", "get-url", "origin")
        if origin != url:
            if offline:
                raise PackageError(
                    f"Cached Git dependency '{name}' has origin '{origin}', "
                    f"not '{url}'."
                )
            _git(destination, "remote", "set-url", "origin", url)
        if not offline:
            _git(destination, "fetch", "--quiet", "origin")
    elif destination.exists():
        raise PackageError(
            f"Package cache path exists but is not a Git checkout: {destination}"
        )
    else:
        if offline:
            raise PackageError(
                f"Git dependency '{name}' is not cached for offline installation."
            )
        _git(root, "clone", "--quiet", "--no-checkout", url, str(destination))
    if offline:
        try:
            _git(destination, "cat-file", "-e", f"{revision}^{{commit}}")
        except PackageError as error:
            raise PackageError(
                f"Git revision for '{name}' is not cached for offline installation."
            ) from error
    _git(destination, "checkout", "--quiet", "--detach", revision)
    if not (destination / MANIFEST_NAME).is_file():
        raise PackageError(f"Git dependency '{name}' has no {MANIFEST_NAME}.")
    return destination


def _validate_dependency(root: Path, name: str, dependency_root: Path) -> None:
    dependency_manifest = read_manifest(dependency_root)
    if dependency_manifest["name"] != name:
        raise PackageError(
            f"Dependency '{name}' points to package "
            f"'{dependency_manifest['name']}' at {dependency_root}."
        )
    resolve_entry(dependency_root, dependency_manifest)


def install(
    root: Path,
    update: bool | set[str] = False,
    offline: bool = False,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    resolved_root = root.resolve()
    from .registry import cache_lock

    with cache_lock(resolved_root):
        return _Resolver(resolved_root, update, offline, progress).run()


def _install(
    root: Path,
    update: bool | set[str],
    package_stack: list[str],
    locked_dependencies: dict[str, Any] | None = None,
    offline: bool = False,
) -> dict[str, Any]:
    """Backward-compatible internal wrapper around the project resolver."""
    return install(root, update, offline)


def check(root: Path) -> None:
    _check(root.resolve(), [])


def _check(
    root: Path,
    package_stack: list[str],
    expected_dependencies: dict[str, Any] | None = None,
) -> None:
    manifest = read_manifest(root)
    lock = read_lockfile(root)
    lock_version = lock["lock_version"]
    nested_graph = lock_version in (2, LOCK_VERSION)
    package_name = manifest["name"]
    if package_name in package_stack:
        cycle = " -> ".join((*package_stack, package_name))
        raise PackageError(f"Dependency cycle detected: {cycle}.")
    package_stack = [*package_stack, package_name]
    manifest_dependencies = manifest["dependencies"]
    locked_dependencies = lock["dependencies"]
    legacy_graph = lock_version == 1
    if (
        expected_dependencies is not None
        and locked_dependencies != expected_dependencies
    ):
        raise PackageError(
            f"Dependency graph for package '{package_name}' differs from the "
            "root lockfile; run 'yubapkg package install'."
        )
    if set(manifest_dependencies) != set(locked_dependencies):
        raise PackageError(
            "Manifest dependencies do not match the lockfile; run "
            "'yubapkg package install'."
        )
    for name, source in manifest_dependencies.items():
        entry = locked_dependencies.get(name)
        if not isinstance(entry, dict) or entry.get("source") != source:
            raise PackageError(
                f"Dependency '{name}' differs from the lockfile; "
                "run 'yubapkg package install'."
            )
        package = entry.get("package")
        nested_dependencies = entry.get("dependencies")
        if not legacy_graph:
            if not isinstance(package, dict):
                raise PackageError(
                    f"Lockfile entry for '{name}' has no package identity; "
                    "run 'yubapkg package install'."
                )
            if not isinstance(nested_dependencies, dict):
                raise PackageError(
                    f"Lockfile entry for '{name}' has no locked dependency graph; "
                    "run 'yubapkg package install'."
                )
        resolved = entry.get("resolved")
        if not isinstance(resolved, dict):
            raise PackageError(f"Lockfile entry for '{name}' is malformed.")
        if "path" in source:
            expected_path = Path(source["path"]).as_posix()
            if resolved.get("path") != expected_path:
                raise PackageError(f"Lockfile path for '{name}' is inconsistent.")
            dependency_root = (root / resolved["path"]).resolve()
            if not dependency_root.is_dir():
                raise PackageError(f"Path dependency '{name}' is missing: {dependency_root}")
        elif "registry" in source:
            if not nested_graph:
                raise PackageError(
                    "Registry dependencies require lockfile format 3; run "
                    "'yubapkg package install'."
                )
            from .registry import verify_cached_installation

            if resolved.get("version") is None:
                raise PackageError(f"Registry lock entry for '{name}' has no version.")
            dependency_root = verify_cached_installation(root, name, resolved)
        else:
            revision = resolved.get("rev")
            if not isinstance(revision, str) or not _COMMIT_ID.fullmatch(revision):
                raise PackageError(f"Lockfile entry for '{name}' has no valid Git revision.")
            dependency_root = root / PACKAGE_CACHE / name
            if not (dependency_root / ".git").is_dir():
                raise PackageError(
                    f"Git dependency '{name}' is not installed; run "
                    "'yubapkg package install'."
                )
            installed_revision = _git(dependency_root, "rev-parse", "HEAD")
            if installed_revision != revision:
                raise PackageError(
                    f"Installed Git dependency '{name}' is at {installed_revision}, "
                    f"not locked revision {revision}."
                )
            origin = _git(dependency_root, "remote", "get-url", "origin")
            if origin != source["git"]:
                raise PackageError(
                    f"Installed Git dependency '{name}' has origin '{origin}', "
                    f"not '{source['git']}'."
                )
        _validate_dependency(root, name, dependency_root)
        dependency_manifest = read_manifest(dependency_root)
        expected_package = {
            field: dependency_manifest[field]
            for field in ("name", "version", "entry", "yubalang")
        }
        if not legacy_graph and package != expected_package:
            raise PackageError(
                f"Package '{name}' metadata differs from the lockfile; "
                "run 'yubapkg package install'."
            )
        if nested_graph:
            _check(dependency_root, package_stack, nested_dependencies)


def resolve_dependency(root: Path, name: str) -> Path | None:
    manifest = read_manifest(root)
    if name not in manifest["dependencies"]:
        return None
    check(root)
    entry = read_lockfile(root)["dependencies"][name]
    resolved = entry["resolved"]
    if "path" in resolved:
        return (root / resolved["path"]).resolve()
    if "registry" in resolved:
        return (root / ".yuba" / "packages" / name).resolve()
    return (root / PACKAGE_CACHE / name).resolve()


def resolve_entry(root: Path, manifest: dict[str, Any]) -> Path:
    entry = Path(manifest["entry"])
    package_root = root.resolve()
    resolved = (package_root / entry).resolve()
    if entry.is_absolute() or package_root not in resolved.parents:
        raise PackageError(
            f"Package entry '{manifest['entry']}' must stay inside {package_root}."
        )
    if not resolved.is_file():
        raise PackageError(f"Package entry file does not exist: {resolved}")
    return resolved


def initialize_project(path: Path) -> Path:
    root = path.resolve()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise PackageError(f"Cannot create project directory '{root}': {error}") from error
    manifest_path = root / MANIFEST_NAME
    if manifest_path.exists():
        raise PackageError(f"Manifest already exists: {manifest_path}")
    name = re.sub(r"[^A-Za-z0-9_-]", "-", root.name) or "project"
    if not name or not name[0].isalpha():
        name = f"project-{name}".rstrip("-")
    _validate_name(name)
    _write_json(
        manifest_path,
        {
            "name": name,
            "version": "0.1.0",
            "entry": "main.yl",
            "yubalang": SUPPORTED_YUBALANG,
            "dependencies": {},
        },
    )
    entry = root / "main.yl"
    if not entry.exists():
        try:
            entry.write_text('text output "Hello from YubaLANG!"\n', encoding="utf-8")
        except OSError as error:
            manifest_path.unlink(missing_ok=True)
            raise PackageError(f"Cannot create entry file '{entry}': {error}") from error
    return root
