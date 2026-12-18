"""Package validation, deterministic archive building, and publish dry runs."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import tarfile
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .core import (
    MANIFEST_NAME,
    PackageError,
    _WINDOWS_RESERVED_NAMES,
    read_manifest,
    resolve_entry,
)
from .registry import MAX_ARCHIVE_FILES, MAX_EXPANDED_BYTES

ARCHIVE_SUFFIX = ".tar.gz"
_KNOWN_MANIFEST_FIELDS = frozenset(
    {
        "name",
        "version",
        "entry",
        "yubalang",
        "dependencies",
        "description",
        "license",
        "authors",
        "attribution",
    }
)


@dataclass(frozen=True)
class ValidationIssue:
    level: str
    message: str


@dataclass(frozen=True)
class PackageFile:
    path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class PackageArchive:
    root: Path
    manifest: dict[str, Any]
    name: str
    version: str
    files: tuple[PackageFile, ...]
    archive_bytes: bytes
    sha256: str
    tree_sha256: str
    metadata: dict[str, Any]
    search_entry: dict[str, str]
    output_path: Path | None = None

    @property
    def default_filename(self) -> str:
        return f"{self.name}-{self.version}{ARCHIVE_SUFFIX}"

    @property
    def default_artifact_path(self) -> str:
        return f"artifacts/{self.default_filename}"


def _is_excluded(relative: PurePosixPath) -> bool:
    if any(part in (".yuba", ".git") for part in relative.parts):
        return True
    return relative.name == "yuba.lock.json"


def _portable_problem(path: PurePosixPath) -> str | None:
    text = str(path)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return "path is not valid UTF-8"
    if not text or "\\" in text:
        return "path contains a backslash or is empty"
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        return "path contains control characters"
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        return "path is absolute or contains traversal components"
    for part in path.parts:
        if (
            ":" in part
            or part.rstrip(" .") != part
            or part.split(".", 1)[0].casefold() in _WINDOWS_RESERVED_NAMES
            or part.casefold() in (".yuba", ".git")
        ):
            return f"path component '{part}' is not portable"
    return None


def _collect_files(
    root: Path,
    exclude: set[Path],
    errors: list[ValidationIssue],
) -> list[tuple[str, Path]]:
    root = root.resolve()
    found: list[tuple[str, Path]] = []
    seen: dict[str, str] = {}
    total_size = 0
    aborted = False

    def visit(directory: Path) -> None:
        nonlocal total_size, aborted
        if aborted:
            return
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name)
        except OSError as error:
            errors.append(
                ValidationIssue("error", f"Cannot inspect package directory '{directory}': {error}")
            )
            return
        for entry in entries:
            if aborted:
                return
            path = Path(entry.path)
            relative = PurePosixPath(path.relative_to(root).as_posix())
            if _is_excluded(relative):
                continue
            if path.resolve() in exclude:
                continue
            if path.is_symlink():
                errors.append(
                    ValidationIssue(
                        "error", f"Package contains an unsupported symbolic link: {relative}"
                    )
                )
                continue
            try:
                is_directory = entry.is_dir(follow_symlinks=False)
                is_file = entry.is_file(follow_symlinks=False)
            except OSError as error:
                errors.append(
                    ValidationIssue("error", f"Cannot inspect package file '{relative}': {error}")
                )
                continue
            if is_directory:
                visit(path)
                continue
            if not is_file:
                errors.append(
                    ValidationIssue(
                        "error", f"Package contains an unsupported file type: {relative}"
                    )
                )
                continue
            problem = _portable_problem(relative)
            if problem is not None:
                errors.append(
                    ValidationIssue("error", f"Unsafe package path '{relative}': {problem}.")
                )
                continue
            folded = unicodedata.normalize("NFC", str(relative)).casefold()
            if folded in seen:
                errors.append(
                    ValidationIssue(
                        "error",
                        f"Package paths '{seen[folded]}' and '{relative}' collide on "
                        "case-insensitive filesystems.",
                    )
                )
                continue
            seen[folded] = str(relative)
            try:
                size = entry.stat(follow_symlinks=False).st_size
            except OSError as error:
                errors.append(
                    ValidationIssue("error", f"Cannot read package file '{relative}': {error}")
                )
                continue
            total_size += size
            if len(found) >= MAX_ARCHIVE_FILES:
                errors.append(
                    ValidationIssue(
                        "error",
                        f"Package contains more than {MAX_ARCHIVE_FILES} files.",
                    )
                )
                aborted = True
                return
            if total_size > MAX_EXPANDED_BYTES:
                errors.append(
                    ValidationIssue(
                        "error",
                        f"Package expands beyond {MAX_EXPANDED_BYTES} bytes.",
                    )
                )
                aborted = True
                return
            found.append((str(relative), path))

    visit(root)
    found.sort(key=lambda item: item[0].encode("utf-8"))
    return found


def validate_package(root: Path) -> list[ValidationIssue]:
    root = root.resolve()
    issues: list[ValidationIssue] = []
    if not (root / MANIFEST_NAME).is_file():
        return [ValidationIssue("error", f"No {MANIFEST_NAME} found in {root}.")]
    try:
        manifest = read_manifest(root)
    except PackageError as error:
        return [ValidationIssue("error", str(error))]
    unknown = sorted(set(manifest) - _KNOWN_MANIFEST_FIELDS - {"dependencies"})
    for field in unknown:
        issues.append(
            ValidationIssue("warning", f"Manifest field '{field}' is not recognized.")
        )
    if "license" not in manifest:
        issues.append(
            ValidationIssue("warning", "Manifest has no 'license' metadata.")
        )
    if "authors" not in manifest:
        issues.append(
            ValidationIssue("warning", "Manifest has no 'authors' attribution metadata.")
        )
    entry = PurePosixPath(Path(manifest["entry"]).as_posix())
    if any(part.casefold() in (".yuba", ".git") for part in entry.parts):
        issues.append(
            ValidationIssue("error", "Manifest entry must not live inside .yuba or .git.")
        )
    else:
        try:
            resolve_entry(root, manifest)
        except PackageError as error:
            issues.append(ValidationIssue("error", str(error)))
    files = _collect_files(root, set(), issues)
    file_names = {name for name, _ in files}
    if MANIFEST_NAME not in file_names:
        issues.append(ValidationIssue("error", f"{MANIFEST_NAME} is not a package file."))
    return issues


def _build_archive_bytes(
    files: list[tuple[str, Path]],
) -> tuple[bytes, tuple[PackageFile, ...]]:
    output = io.BytesIO()
    file_digests: list[PackageFile] = []
    with gzip.GzipFile(
        filename="", mode="wb", fileobj=output, mtime=0, compresslevel=9
    ) as compressed:
        with tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive:
            for relative, path in files:
                try:
                    data = path.read_bytes()
                except OSError as error:
                    raise PackageError(
                        f"Cannot read package file '{relative}': {error}"
                    ) from error
                info = tarfile.TarInfo(relative)
                info.size = len(data)
                info.mtime = 0
                info.mode = 0o644
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                info.type = tarfile.REGTYPE
                archive.addfile(info, io.BytesIO(data))
                file_digests.append(
                    PackageFile(
                        path=relative,
                        size=len(data),
                        sha256=hashlib.sha256(data).hexdigest(),
                    )
                )
    return output.getvalue(), tuple(file_digests)


def _tree_digest(files: list[tuple[str, Path]]) -> str:
    digest = hashlib.sha256()
    for relative, path in files:
        encoded = relative.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
        try:
            with path.open("rb") as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError as error:
            raise PackageError(f"Cannot read package file '{relative}': {error}") from error
    return digest.hexdigest()


def build_package(
    root: Path,
    *,
    exclude: set[Path] | None = None,
    output_path: Path | None = None,
) -> PackageArchive:
    root = root.resolve()
    issues = validate_package(root)
    errors = [issue for issue in issues if issue.level == "error"]
    if errors:
        raise PackageError(
            "Package validation failed: " + "; ".join(issue.message for issue in errors)
        )
    manifest = read_manifest(root)
    excluded = {path.resolve() for path in (exclude or set())}
    if output_path is not None:
        excluded.add(output_path.resolve())
    collected_errors: list[ValidationIssue] = []
    files = _collect_files(root, excluded, collected_errors)
    if collected_errors:
        raise PackageError(
            "Package validation failed: "
            + "; ".join(issue.message for issue in collected_errors)
        )
    archive_bytes, file_info = _build_archive_bytes(files)
    digest = hashlib.sha256(archive_bytes).hexdigest()
    name = manifest["name"]
    version = manifest["version"]
    artifact_path = f"artifacts/{name}-{version}{ARCHIVE_SUFFIX}"
    release = {
        "yubalang": [manifest["yubalang"]],
        "artifact": artifact_path,
        "sha256": digest,
    }
    metadata = {
        "schema_version": 1,
        "name": name,
        "versions": {version: release},
    }
    search_entry = {"name": name}
    if "description" in manifest:
        search_entry["description"] = manifest["description"]
    return PackageArchive(
        root=root,
        manifest=manifest,
        name=name,
        version=version,
        files=file_info,
        archive_bytes=archive_bytes,
        sha256=digest,
        tree_sha256=_tree_digest(files),
        metadata=metadata,
        search_entry=search_entry,
        output_path=output_path,
    )


def pack_package(root: Path, output: Path | None = None) -> PackageArchive:
    root = root.resolve()
    manifest = read_manifest(root)
    filename = f"{manifest['name']}-{manifest['version']}{ARCHIVE_SUFFIX}"
    destination = output if output is not None else root / "dist" / filename
    if destination.exists() and destination.is_dir():
        raise PackageError(f"Package output path is a directory: {destination}")
    destination = destination.resolve()
    protected = {
        (root / MANIFEST_NAME).resolve(),
        (root / manifest["entry"]).resolve(),
    }
    if destination in protected:
        raise PackageError(f"Refusing to overwrite package source file: {destination}")
    archive = build_package(root, output_path=destination)
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.NamedTemporaryFile(
            mode="wb",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        )
        temporary_path = Path(temporary.name)
        try:
            with temporary:
                temporary.write(archive.archive_bytes)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, destination)
        finally:
            temporary_path.unlink(missing_ok=True)
    except OSError as error:
        raise PackageError(f"Cannot write package archive '{destination}': {error}") from error
    return PackageArchive(
        root=archive.root,
        manifest=archive.manifest,
        name=archive.name,
        version=archive.version,
        files=archive.files,
        archive_bytes=archive.archive_bytes,
        sha256=archive.sha256,
        tree_sha256=archive.tree_sha256,
        metadata=archive.metadata,
        search_entry=archive.search_entry,
        output_path=destination,
    )


def publish_dry_run(root: Path) -> PackageArchive:
    root = root.resolve()
    return build_package(root)


def format_dry_run(archive: PackageArchive) -> str:
    lines = [
        f"Dry-run publish for {archive.name}@{archive.version}",
        f"Archive: {archive.default_artifact_path} ({len(archive.archive_bytes)} bytes)",
        f"SHA-256: {archive.sha256}",
        f"Tree SHA-256: {archive.tree_sha256}",
        "Contents:",
    ]
    for file_info in archive.files:
        lines.append(
            f"  {file_info.path} ({file_info.size} bytes, sha256 {file_info.sha256})"
        )
    lines.append("Registry metadata:")
    lines.append(json.dumps(archive.metadata, indent=2, sort_keys=True))
    lines.append("Search index entry:")
    lines.append(json.dumps(archive.search_entry, sort_keys=True))
    lines.append("Dry run only: no files were written and nothing was uploaded.")
    return "\n".join(lines)
