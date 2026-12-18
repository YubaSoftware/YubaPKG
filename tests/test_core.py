import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pkg.core import PackageError, check, initialize_project, install


def write_package(root: Path, name: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "yuba.json").write_text(
        json.dumps(
            {
                "name": name,
                "version": "0.1.0",
                "entry": "main.yl",
                "yubalang": "1.2",
                "dependencies": {},
            }
        ),
        encoding="utf-8",
    )
    (root / "main.yl").write_text('text output "ok"\n', encoding="utf-8")


class PackageCoreTests(unittest.TestCase):
    def test_init_creates_project_manifest_and_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            project = initialize_project(Path(directory) / "sample")
            manifest = json.loads((project / "yuba.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["name"], "sample")
            self.assertEqual(manifest["yubalang"], "1.3")
            self.assertTrue((project / "main.yl").is_file())

    def test_installs_nested_graph_in_yubalang_lockfile_format(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = initialize_project(root / "project")
            first = root / "first"
            second = root / "second"
            write_package(first, "first")
            write_package(second, "second")

            first_manifest_path = first / "yuba.json"
            first_manifest = json.loads(
                first_manifest_path.read_text(encoding="utf-8")
            )
            first_manifest["dependencies"] = {"second": {"path": "../second"}}
            first_manifest_path.write_text(json.dumps(first_manifest), encoding="utf-8")

            project_manifest_path = project / "yuba.json"
            project_manifest = json.loads(
                project_manifest_path.read_text(encoding="utf-8")
            )
            project_manifest["dependencies"] = {"first": {"path": "../first"}}
            project_manifest_path.write_text(
                json.dumps(project_manifest), encoding="utf-8"
            )

            lock = install(project)
            first_entry = lock["dependencies"]["first"]
            self.assertEqual(lock["lock_version"], 3)
            self.assertEqual(
                first_entry["package"],
                {
                    "name": "first",
                    "version": "0.1.0",
                    "entry": "main.yl",
                    "yubalang": "1.2",
                },
            )
            self.assertIn("second", first_entry["dependencies"])
            self.assertEqual(
                first_entry["dependencies"]["second"]["dependencies"], {}
            )
            self.assertTrue((first / "yuba.lock.json").is_file())
            self.assertTrue((second / "yuba.lock.json").is_file())
            check(project)

    def test_accepts_yubalang_1_2_and_rejects_unsupported_versions(self):
        with tempfile.TemporaryDirectory() as directory:
            project = initialize_project(Path(directory) / "project")
            manifest_path = project / "yuba.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

            manifest["yubalang"] = "1.2"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            install(project)

            manifest["yubalang"] = "1.4"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(PackageError, "supports 1.2 and 1.3"):
                install(project)

    def test_rejects_dependency_names_that_collide_on_windows(self):
        with tempfile.TemporaryDirectory() as directory:
            project = initialize_project(Path(directory) / "project")
            manifest_path = project / "yuba.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["dependencies"] = {
                "Widget": {"path": "../widget"},
                "widget": {"path": "../other"},
            }
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            with self.assertRaisesRegex(PackageError, "case-insensitive filesystems"):
                install(project)

    def test_upgrades_format_1_lockfile_without_changing_dependency_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = initialize_project(root / "project")
            dependency = root / "library"
            write_package(dependency, "library")
            manifest_path = project / "yuba.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["dependencies"] = {"library": {"path": "../library"}}
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            old_lock = {
                "lock_version": 1,
                "dependencies": {
                    "library": {
                        "source": {"path": "../library"},
                        "resolved": {"path": "../library"},
                    }
                },
            }
            (project / "yuba.lock.json").write_text(
                json.dumps(old_lock), encoding="utf-8"
            )

            check(project)
            lock = install(project)

            self.assertEqual(lock["lock_version"], 3)
            self.assertEqual(
                lock["dependencies"]["library"]["source"], {"path": "../library"}
            )
            check(project)

    def test_rejects_dependency_cycles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = initialize_project(root / "project")
            library = root / "library"
            write_package(library, "library")

            project_manifest_path = project / "yuba.json"
            project_manifest = json.loads(
                project_manifest_path.read_text(encoding="utf-8")
            )
            project_manifest["dependencies"] = {"library": {"path": "../library"}}
            project_manifest_path.write_text(
                json.dumps(project_manifest), encoding="utf-8"
            )
            library_manifest_path = library / "yuba.json"
            library_manifest = json.loads(
                library_manifest_path.read_text(encoding="utf-8")
            )
            library_manifest["dependencies"] = {"project": {"path": "../project"}}
            library_manifest_path.write_text(
                json.dumps(library_manifest), encoding="utf-8"
            )

            with self.assertRaisesRegex(
                PackageError, "Dependency cycle detected: .* -> .* -> .*"
            ):
                install(project)

    def test_path_dependency_install_check_and_manifest_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = initialize_project(root / "project")
            dependency = root / "library"
            write_package(dependency, "library")
            manifest_path = project / "yuba.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["dependencies"] = {"library": {"path": "../library"}}
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            lock = install(project)
            self.assertEqual(
                lock["dependencies"]["library"]["resolved"]["path"], "../library"
            )
            check(project)

            manifest["dependencies"]["other"] = {"path": "../library"}
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(PackageError, "do not match the lockfile"):
                check(project)

    def test_rejects_dependency_entry_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "package"
            write_package(package, "package")
            manifest_path = package / "yuba.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["entry"] = "../outside.yl"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            project = initialize_project(root / "project")
            project_manifest_path = project / "yuba.json"
            project_manifest = json.loads(
                project_manifest_path.read_text(encoding="utf-8")
            )
            project_manifest["dependencies"] = {
                "package": {"path": "../package"}
            }
            project_manifest_path.write_text(
                json.dumps(project_manifest), encoding="utf-8"
            )
            with self.assertRaisesRegex(PackageError, "must stay inside"):
                install(project)

    def test_git_dependency_is_locked_to_commit_and_stays_stable(self):
        if not shutil.which("git"):
            self.skipTest("Git is not installed")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            write_package(source, "library")
            remote = root / "library.git"
            subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
            subprocess.run(["git", "init", str(source)], check=True, capture_output=True)
            for key, value in (
                ("user.name", "YubaPKG Tests"),
                ("user.email", "tests@example.invalid"),
            ):
                subprocess.run(
                    ["git", "-C", str(source), "config", key, value], check=True
                )
            subprocess.run(["git", "-C", str(source), "add", "."], check=True)
            subprocess.run(
                ["git", "-C", str(source), "commit", "-m", "Initial"],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "-C", str(source), "remote", "add", "origin", str(remote)],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(source), "push", "origin", "HEAD"],
                check=True,
                capture_output=True,
            )
            project = initialize_project(root / "project")
            manifest_path = project / "yuba.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["dependencies"] = {"library": {"git": str(remote)}}
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            first = install(project)
            first_revision = first["dependencies"]["library"]["resolved"]["rev"]
            self.assertRegex(first_revision, r"^[0-9a-f]{40,64}$")
            self.assertEqual(first["lock_version"], 3)
            check(project)
            self.assertEqual(
                install(project)["dependencies"]["library"]["resolved"]["rev"],
                first_revision,
            )

    def test_resolution_is_deterministic_regardless_of_manifest_key_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = initialize_project(root / "project")
            for name in ("alpha", "beta", "gamma"):
                package = root / name
                write_package(package, name)
                manifest_path = package / "yuba.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest["dependencies"] = {
                    "shared": {"path": "../shared"}
                }
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            shared = root / "shared"
            write_package(shared, "shared")
            manifest_path = project / "yuba.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["dependencies"] = {
                "gamma": {"path": "../gamma"},
                "alpha": {"path": "../alpha"},
                "beta": {"path": "../beta"},
            }
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            first = install(project)
            first_bytes = (project / "yuba.lock.json").read_bytes()

            manifest["dependencies"] = {
                "beta": {"path": "../beta"},
                "alpha": {"path": "../alpha"},
                "gamma": {"path": "../gamma"},
            }
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            (project / "yuba.lock.json").unlink()
            second = install(project)
            self.assertEqual(first, second)
            self.assertEqual((project / "yuba.lock.json").read_bytes(), first_bytes)

    def test_rejects_same_package_name_from_different_sources_with_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = initialize_project(root / "project")
            first = root / "first"
            second = root / "second"
            shared_a = root / "shared-a"
            shared_b = root / "shared-b"
            for path, name in (
                (first, "first"),
                (second, "second"),
                (shared_a, "shared"),
                (shared_b, "shared"),
            ):
                write_package(path, name)
            for path, dependency in ((first, "../shared-a"), (second, "../shared-b")):
                manifest_path = path / "yuba.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest["dependencies"] = {"shared": {"path": dependency}}
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            manifest_path = project / "yuba.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["dependencies"] = {
                "first": {"path": "../first"},
                "second": {"path": "../second"},
            }
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaises(PackageError) as caught:
                install(project)
            message = str(caught.exception)
            self.assertIn("different sources", message)
            self.assertIn("project -> first -> shared", message)
            self.assertIn("project -> second -> shared", message)

    def test_rejects_aliases_optional_and_platform_dependency_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            project = initialize_project(Path(directory) / "project")
            manifest_path = project / "yuba.json"
            original = json.loads(manifest_path.read_text(encoding="utf-8"))
            for field, value in (
                ("aliases", {"x": "y"}),
                ("optionalDependencies", {}),
                ("optional_dependencies", {}),
                ("platformDependencies", {}),
                ("platform_dependencies", {}),
            ):
                with self.subTest(field=field):
                    manifest = dict(original)
                    manifest[field] = value
                    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                    with self.assertRaisesRegex(
                        PackageError, f"unsupported field '{field}'"
                    ):
                        install(project)

    def test_rejects_unsupported_lockfile_without_modifying_it(self):
        with tempfile.TemporaryDirectory() as directory:
            project = initialize_project(Path(directory) / "project")
            path = project / "yuba.lock.json"
            path.write_text(
                json.dumps({"lock_version": 99, "dependencies": {}}), encoding="utf-8"
            )
            original = path.read_bytes()
            with self.assertRaisesRegex(PackageError, "Unsupported or malformed lockfile"):
                install(project)
            self.assertEqual(path.read_bytes(), original)
            path.write_text("{not json", encoding="utf-8")
            broken = path.read_bytes()
            with self.assertRaisesRegex(PackageError, "Invalid JSON"):
                install(project)
            self.assertEqual(path.read_bytes(), broken)

    def test_upgrades_format_2_lockfile_and_preserves_nested_graph(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = initialize_project(root / "project")
            first = root / "first"
            second = root / "second"
            write_package(first, "first")
            write_package(second, "second")
            first_manifest_path = first / "yuba.json"
            first_manifest = json.loads(
                first_manifest_path.read_text(encoding="utf-8")
            )
            first_manifest["dependencies"] = {"second": {"path": "../second"}}
            first_manifest_path.write_text(json.dumps(first_manifest), encoding="utf-8")
            second_entry = {
                "source": {"path": "../second"},
                "resolved": {"path": "../second"},
                "package": {
                    "name": "second",
                    "version": "0.1.0",
                    "entry": "main.yl",
                    "yubalang": "1.2",
                },
                "dependencies": {},
            }
            (second / "yuba.lock.json").write_text(
                json.dumps({"lock_version": 2, "dependencies": {}}),
                encoding="utf-8",
            )
            (first / "yuba.lock.json").write_text(
                json.dumps(
                    {"lock_version": 2, "dependencies": {"second": second_entry}}
                ),
                encoding="utf-8",
            )
            old_lock = {
                "lock_version": 2,
                "dependencies": {
                    "first": {
                        "source": {"path": "../first"},
                        "resolved": {"path": "../first"},
                        "package": {
                            "name": "first",
                            "version": "0.1.0",
                            "entry": "main.yl",
                            "yubalang": "1.2",
                        },
                        "dependencies": {
                            "second": second_entry,
                        },
                    }
                },
            }
            (project / "yuba.lock.json").write_text(
                json.dumps(old_lock), encoding="utf-8"
            )
            manifest_path = project / "yuba.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["dependencies"] = {"first": {"path": "../first"}}
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            check(project)
            upgraded = install(project)
            self.assertEqual(upgraded["lock_version"], 3)
            self.assertIn(
                "second",
                upgraded["dependencies"]["first"]["dependencies"],
            )
            check(project)


if __name__ == "__main__":
    unittest.main()
