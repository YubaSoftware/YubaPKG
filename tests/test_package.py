import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path, PurePosixPath

from pkg.core import PackageError, initialize_project, read_manifest
from pkg.package import (
    _portable_problem,
    build_package,
    format_dry_run,
    pack_package,
    publish_dry_run,
    validate_package,
)


def write_manifest(root: Path, **updates) -> None:
    path = root / "yuba.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest.update(updates)
    path.write_text(json.dumps(manifest), encoding="utf-8")


class PackageValidationAndArchiveTests(unittest.TestCase):
    def test_pack_is_deterministic_and_excludes_cache_and_lockfiles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = initialize_project(Path(directory) / "sample")
            write_manifest(
                root,
                description="Sample package",
                license="MIT",
                authors=["YubaPKG Tests"],
                attribution="Copyright YubaPKG Tests",
            )
            (root / "zeta.txt").write_text("zeta\n", encoding="utf-8")
            (root / "nested").mkdir()
            (root / "nested" / "alpha.txt").write_text("alpha\n", encoding="utf-8")
            (root / "nested" / "yuba.lock.json").write_text("{}", encoding="utf-8")
            (root / "yuba.lock.json").write_text("{}", encoding="utf-8")
            for excluded in (root / ".yuba", root / ".git"):
                excluded.mkdir()
                (excluded / "ignored.txt").write_text("ignored\n", encoding="utf-8")

            first = pack_package(root)
            self.assertEqual(first.output_path, root / "dist" / "sample-0.1.0.tar.gz")
            self.assertEqual(first.output_path.read_bytes(), first.archive_bytes)
            self.assertEqual(len(first.sha256), 64)
            self.assertEqual(len(first.tree_sha256), 64)
            self.assertEqual(
                [item.path for item in first.files],
                ["main.yl", "nested/alpha.txt", "yuba.json", "zeta.txt"],
            )
            self.assertEqual(first.archive_bytes[4:8], b"\x00\x00\x00\x00")

            with tarfile.open(
                fileobj=io.BytesIO(first.archive_bytes), mode="r:gz"
            ) as archive:
                members = archive.getmembers()
                self.assertEqual(
                    [member.name for member in members],
                    [item.path for item in first.files],
                )
                for member in members:
                    self.assertEqual(member.mtime, 0)
                    self.assertEqual(member.uid, 0)
                    self.assertEqual(member.gid, 0)
                    self.assertEqual(member.uname, "")
                    self.assertEqual(member.gname, "")
                    self.assertEqual(member.mode, 0o644)
                    self.assertTrue(member.isfile())

            for path in (root / "zeta.txt", root / "nested" / "alpha.txt"):
                os.utime(path, (1_700_000_000, 1_700_000_000))
            second = pack_package(root)
            self.assertEqual(second.archive_bytes, first.archive_bytes)
            self.assertEqual(second.sha256, first.sha256)
            self.assertEqual(second.tree_sha256, first.tree_sha256)
            self.assertEqual(second.files, first.files)

            metadata = first.metadata
            self.assertEqual(metadata["schema_version"], 1)
            self.assertEqual(metadata["name"], "sample")
            release = metadata["versions"]["0.1.0"]
            self.assertEqual(release["yubalang"], ["1.3"])
            self.assertEqual(release["artifact"], "artifacts/sample-0.1.0.tar.gz")
            self.assertEqual(release["sha256"], hashlib.sha256(first.archive_bytes).hexdigest())
            self.assertEqual(first.search_entry, {"name": "sample", "description": "Sample package"})

    def test_pack_custom_output_outside_project_and_refuses_source_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            root = initialize_project(Path(directory) / "sample")
            output = Path(directory) / "custom" / "release.tar.gz"
            archive = pack_package(root, output)
            self.assertEqual(archive.output_path, output.resolve())
            self.assertEqual(output.read_bytes(), archive.archive_bytes)
            self.assertEqual(list((root / "dist").glob("*")) if (root / "dist").exists() else [], [])
            with self.assertRaisesRegex(PackageError, "Refusing to overwrite"):
                pack_package(root, root / "yuba.json")
            with self.assertRaisesRegex(PackageError, "Refusing to overwrite"):
                pack_package(root, root / "main.yl")

    def test_validate_reports_warnings_and_metadata_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = initialize_project(Path(directory) / "sample")
            issues = validate_package(root)
            self.assertTrue(all(issue.level == "warning" for issue in issues))
            self.assertEqual(
                {issue.message for issue in issues},
                {
                    "Manifest has no 'license' metadata.",
                    "Manifest has no 'authors' attribution metadata.",
                },
            )
            base_manifest = {
                "name": "sample",
                "version": "0.1.0",
                "entry": "main.yl",
                "yubalang": "1.3",
                "dependencies": {},
            }
            for updates, expected in (
                ({"description": "Line one\nline two"}, "description"),
                ({"license": ""}, "'license'"),
                ({"authors": []}, "'authors'"),
                ({"attribution": "bad\x00value"}, "'attribution'"),
                ({"authors": [""]}, "'authors'"),
                ({"license": ["MIT"]}, "'license'"),
            ):
                with self.subTest(updates=updates):
                    manifest = dict(base_manifest)
                    manifest.update({"license": "MIT", "authors": ["Author"]})
                    manifest.update(updates)
                    (root / "yuba.json").write_text(
                        json.dumps(manifest), encoding="utf-8"
                    )
                    issues = validate_package(root)
                    self.assertTrue(
                        any(expected in issue.message for issue in issues),
                        [issue.message for issue in issues],
                    )
                    with self.assertRaises(PackageError):
                        pack_package(root)
            (root / "yuba.json").write_text(
                json.dumps(
                    {
                        "name": "sample",
                        "version": "0.1.0",
                        "entry": "main.yl",
                        "yubalang": "1.3",
                        "dependencies": {},
                        "experimental": True,
                    }
                ),
                encoding="utf-8",
            )
            issues = validate_package(root)
            self.assertIn(
                "Manifest field 'experimental' is not recognized.",
                [issue.message for issue in issues],
            )
            self.assertEqual(len(pack_package(root).files), 2)

    def test_validate_checks_manifest_identity_entry_and_unsupported_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            root = initialize_project(Path(directory) / "sample")
            write_manifest(root, version="1.2")
            self.assertIn(
                "invalid version", validate_package(root)[0].message
            )
            write_manifest(root, version="0.1.0", entry="missing.yl")
            issues = validate_package(root)
            self.assertTrue(any("entry file does not exist" in i.message for i in issues))

            write_manifest(
                root,
                entry="main.yl",
                optionalDependencies={"optional": {"registry": "*"}},
            )
            issues = validate_package(root)
            self.assertTrue(any("unsupported field" in i.message for i in issues))

            for field in ("aliases", "optionalDependencies", "platformDependencies", "platform_dependencies"):
                (root / "yuba.json").write_text(
                    json.dumps(
                        {
                            "name": "sample",
                            "version": "0.1.0",
                            "entry": "main.yl",
                            "yubalang": "1.3",
                            "dependencies": {},
                            field: {},
                        }
                    ),
                    encoding="utf-8",
                )
                issues = validate_package(root)
                self.assertTrue(
                    any(
                        "unsupported field" in issue.message and field in issue.message
                        for issue in issues
                    ),
                    [issue.message for issue in issues],
                )

            (root / "yuba.json").unlink()
            issues = validate_package(root)
            self.assertEqual(issues[0].message, f"No yuba.json found in {root.resolve()}.")

    def test_validate_rejects_symlink_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = initialize_project(Path(directory) / "sample")
            link = root / "link.txt"
            try:
                os.symlink(root / "main.yl", link)
            except (OSError, NotImplementedError):
                self.skipTest("Symbolic links are not available")
            issues = validate_package(root)
            self.assertTrue(
                any("symbolic link" in issue.message for issue in issues)
            )
            with self.assertRaisesRegex(PackageError, "symbolic link"):
                build_package(root)

    def test_portable_path_rules_reject_unsafe_components(self):
        cases = {
            "../outside": "traversal",
            "/absolute": "absolute",
            "C:/drive": "portable",
            "trailing ": "portable",
            "bad\\path": "backslash",
            "control\x01name": "control",
            "CON.txt": "portable",
            "trailing.": "portable",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                problem = _portable_problem(PurePosixPath(value))
                self.assertIsNotNone(problem)
                self.assertIn(expected, problem)
        self.assertIsNone(_portable_problem(PurePosixPath("nested/file.txt")))

    def test_publish_dry_run_reports_metadata_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = initialize_project(Path(directory) / "sample")
            write_manifest(root, license="MIT", authors=["Author"])
            before = sorted(path.relative_to(root).as_posix() for path in root.rglob("*"))
            archive = publish_dry_run(root)
            after = sorted(path.relative_to(root).as_posix() for path in root.rglob("*"))
            self.assertEqual(before, after)
            self.assertEqual(archive.sha256, hashlib.sha256(archive.archive_bytes).hexdigest())
            text = format_dry_run(archive)
            self.assertIn("Dry-run publish for sample@0.1.0", text)
            self.assertIn("artifacts/sample-0.1.0.tar.gz", text)
            self.assertIn("Registry metadata:", text)
            self.assertIn("yuba.json", text)
            self.assertIn("Dry run only: no files were written and nothing was uploaded.", text)


if __name__ == "__main__":
    unittest.main()
