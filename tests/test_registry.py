import concurrent.futures
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from pkg.core import (
    PackageError,
    check,
    initialize_project,
    install,
    read_lockfile,
    resolve_dependency,
)
from pkg.cli import main
from pkg.package import pack_package
from pkg.registry import _extract_archive, _read_response
from support import RegistryServer, package_archive


@contextlib.contextmanager
def isolated_environment(directory, **extra):
    clean = dict(os.environ)
    for key in (
        "YUBAPKG_REGISTRY_URL",
        "YUBAPKG_REGISTRY_MIRRORS",
        "YUBAPKG_HTTP_TIMEOUT",
        "YUBAPKG_HTTP_RETRIES",
        "YUBAPKG_HTTP_BACKOFF",
        "YUBAPKG_CONCURRENCY",
        "YUBAPKG_LOCK_TIMEOUT",
    ):
        clean.pop(key, None)
    clean["YUBAPKG_CACHE_DIR"] = str(Path(directory) / "shared-cache")
    clean.update(extra)
    with patch.dict(os.environ, clean, clear=True):
        yield


def registry_project(directory, dependencies, name="app"):
    root = initialize_project(Path(directory) / name)
    manifest_path = root / "yuba.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["dependencies"] = dependencies
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return root


class RegistryIntegrationTests(unittest.TestCase):
    def test_search_info_and_outdated_leave_lockfile_unchanged(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            registry.add_package("widget", "1.0.0")
            root = initialize_project(Path(directory) / "app")
            manifest_path = root / "yuba.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["dependencies"] = {"widget": {"registry": "*"}}
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                install(root)
                metadata = json.loads(registry.metadata["widget"])
                metadata["versions"]["1.1.0"] = dict(
                    metadata["versions"]["1.0.0"]
                )
                registry.metadata["widget"] = json.dumps(metadata).encode("utf-8")
                registry.search_index = json.dumps(
                    {
                        "schema_version": 1,
                        "packages": [
                            {
                                "name": "widget",
                                "description": "Small utility helpers",
                            }
                        ],
                    }
                ).encode("utf-8")
                lock_before = (root / "yuba.lock.json").read_bytes()
                with patch("pathlib.Path.cwd", return_value=root):
                    search_output = io.StringIO()
                    with contextlib.redirect_stdout(search_output):
                        self.assertEqual(main(["package", "search", "utility"]), 0)
                    self.assertIn("widget - Small utility helpers", search_output.getvalue())

                    info_output = io.StringIO()
                    with contextlib.redirect_stdout(info_output):
                        self.assertEqual(main(["package", "info", "widget", "1.0.0"]), 0)
                    self.assertIn("1.0.0:", info_output.getvalue())

                    outdated_output = io.StringIO()
                    with contextlib.redirect_stdout(outdated_output):
                        self.assertEqual(main(["package", "outdated"]), 0)
                    self.assertIn("widget 1.0.0 -> 1.1.0", outdated_output.getvalue())
                self.assertEqual((root / "yuba.lock.json").read_bytes(), lock_before)

    def test_installs_transitive_registry_dependencies_and_uses_cache_offline(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            registry.add_package("leaf", "1.1.0")
            registry.add_package(
                "widget", "1.4.0", {"leaf": {"registry": "^1.0.0"}}
            )
            widget_metadata = json.loads(registry.metadata["widget"])
            registry.add_package("widget", "1.6.0")
            newest_metadata = json.loads(registry.metadata["widget"])
            newest_metadata["versions"]["1.6.0"]["yanked"] = True
            newest_metadata["versions"].update(widget_metadata["versions"])
            registry.metadata["widget"] = json.dumps(newest_metadata).encode("utf-8")
            root = initialize_project(Path(directory) / "app")
            (root / "main.yl").write_text("import widget\n", encoding="utf-8")

            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                with patch("pathlib.Path.cwd", return_value=root):
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(
                            main(
                                [
                                    "package",
                                    "add",
                                    "widget",
                                    "--registry",
                                    "^1.2.0",
                                ]
                            ),
                            0,
                        )
                lock = install(root)
                check(root)
                widget = resolve_dependency(root, "widget")
                self.assertEqual(widget, root / ".yuba" / "packages" / "widget")
                self.assertTrue((widget / ".yuba" / "packages" / "leaf").is_dir())
                with patch("pathlib.Path.cwd", return_value=root):
                    with contextlib.redirect_stdout(io.StringIO()):
                        listed = io.StringIO()
                        with contextlib.redirect_stdout(listed):
                            self.assertEqual(main(["package", "list"]), 0)
                        self.assertIn("widget: ^1.2.0", listed.getvalue())
                        self.assertEqual(main(["package", "update", "widget"]), 0)
                        self.assertEqual(main(["package", "install", "--offline"]), 0)
                        self.assertEqual(main(["package", "install", "--frozen"]), 0)

            self.assertEqual(lock["lock_version"], 3)
            self.assertEqual(lock["dependencies"]["widget"]["resolved"]["version"], "1.4.0")
            self.assertTrue(
                any(name == "widget" and etag for name, etag in registry.metadata_requests)
            )
            language_entry = Path(__file__).resolve().parents[2] / "YubaLANG" / "YubaLANG.py"
            if not language_entry.is_file():
                self.skipTest("Adjacent YubaLANG checkout is not available.")
            environment = os.environ.copy()
            environment.pop("YUBAPKG_REGISTRY_URL", None)
            run = subprocess.run(
                [sys.executable, str(language_entry), "run", str(root)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=environment,
                check=False,
            )
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn("registry package", run.stdout)

    def test_rejects_bad_artifact_digest_before_install(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            registry.add_package("widget", "1.0.0")
            metadata = json.loads(registry.metadata["widget"])
            metadata["versions"]["1.0.0"]["sha256"] = "0" * 64
            registry.metadata["widget"] = json.dumps(metadata).encode("utf-8")
            root = initialize_project(Path(directory) / "app")
            manifest_path = root / "yuba.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["dependencies"] = {"widget": {"registry": "*"}}
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                with self.assertRaisesRegex(PackageError, "SHA-256 mismatch"):
                    install(root)
            self.assertFalse((root / ".yuba" / "packages" / "widget").exists())

    def test_failed_reinstall_restores_previous_package(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            registry.add_package("widget", "1.0.0")
            root = initialize_project(Path(directory) / "app")
            manifest_path = root / "yuba.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["dependencies"] = {"widget": {"registry": "*"}}
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                install(root)
                package = root / ".yuba" / "packages" / "widget"
                (package / "main.yl").write_text("modified\n", encoding="utf-8")
                real_replace = os.replace
                calls = 0

                def fail_install_swap(source, destination):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        raise OSError("simulated replacement failure")
                    return real_replace(source, destination)

                with patch("pkg.registry.os.replace", side_effect=fail_install_swap):
                    with self.assertRaisesRegex(PackageError, "Cannot install 'widget@1.0.0'"):
                        install(root)

            self.assertEqual(
                (package / "main.yl").read_text(encoding="utf-8"),
                "modified\n",
            )
            self.assertEqual(list(package.parent.glob(".widget.previous.*")), [])

    def test_archive_extraction_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive_path = root / "unsafe.tar.gz"
            payload = io.BytesIO()
            with tarfile.open(fileobj=payload, mode="w:gz") as archive:
                data = b"escaped"
                member = tarfile.TarInfo("../outside.txt")
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
            archive_path.write_bytes(payload.getvalue())

            with self.assertRaisesRegex(PackageError, "unsafe archive entry"):
                _extract_archive(archive_path, root / "extract")
            self.assertFalse((root / "outside.txt").exists())

    def test_registry_redirect_cannot_leave_trusted_origin(self):
        with RegistryServer() as registry:
            with self.assertRaisesRegex(PackageError, "redirects must remain"):
                _read_response(f"{registry.endpoint}/redirect", {}, 1024)

    def test_archive_extraction_rejects_reserved_windows_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive_path = root / "reserved.tar.gz"
            payload = io.BytesIO()
            with tarfile.open(fileobj=payload, mode="w:gz") as archive:
                data = b"not portable"
                member = tarfile.TarInfo("CON.txt")
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
            archive_path.write_bytes(payload.getvalue())

            with self.assertRaisesRegex(PackageError, "unsafe archive entry"):
                _extract_archive(archive_path, root / "extract")

    def test_global_constraints_select_one_version_and_report_conflict_paths(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            for version in ("1.0.0", "1.2.0", "1.5.0"):
                registry.add_package("shared", version)
            registry.add_package(
                "alpha", "1.0.0", {"shared": {"registry": "^1.0.0"}}
            )
            registry.add_package(
                "beta", "1.0.0", {"shared": {"registry": "<1.5.0"}}
            )
            root = registry_project(
                directory,
                {"alpha": {"registry": "^1.0.0"}, "beta": {"registry": "^1.0.0"}},
                name="consistent",
            )
            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                lock = install(root)
                self.assertEqual(
                    lock["dependencies"]["alpha"]["dependencies"]["shared"]["resolved"][
                        "version"
                    ],
                    "1.2.0",
                )
                self.assertEqual(
                    lock["dependencies"]["beta"]["dependencies"]["shared"]["resolved"][
                        "version"
                    ],
                    "1.2.0",
                )
                check(root)
                first_lock = (root / "yuba.lock.json").read_bytes()
                install(root)
                self.assertEqual((root / "yuba.lock.json").read_bytes(), first_lock)

            registry.add_package("shared", "2.0.0")
            registry.add_package(
                "gamma", "1.0.0", {"shared": {"registry": ">=2.0.0"}}
            )
            conflict = registry_project(
                directory,
                {"alpha": {"registry": "^1.0.0"}, "gamma": {"registry": "^1.0.0"}},
                name="conflict",
            )
            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                with self.assertRaises(PackageError) as caught:
                    install(conflict)
            message = str(caught.exception)
            self.assertIn("conflict -> alpha -> shared", message)
            self.assertIn("conflict -> gamma -> shared", message)
            self.assertIn("^1.0.0", message)
            self.assertIn(">=2.0.0", message)
            self.assertFalse((conflict / "yuba.lock.json").exists())

    def test_locked_constraint_conflict_requires_explicit_update(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            for version in ("1.0.0", "1.2.0", "1.5.0"):
                registry.add_package("shared", version)
            registry.add_package(
                "alpha", "1.0.0", {"shared": {"registry": "^1.0.0"}}
            )
            root = registry_project(
                directory, {"alpha": {"registry": "^1.0.0"}}, name="locked"
            )
            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                first = install(root)
                self.assertEqual(
                    first["dependencies"]["alpha"]["dependencies"]["shared"]["resolved"][
                        "version"
                    ],
                    "1.5.0",
                )
                registry.add_package(
                    "beta", "1.0.0", {"shared": {"registry": "<1.5.0"}}
                )
                manifest_path = root / "yuba.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest["dependencies"]["beta"] = {"registry": "^1.0.0"}
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                locked_before = (root / "yuba.lock.json").read_bytes()
                with self.assertRaisesRegex(
                    PackageError, "Locked registry release 'shared@1.5.0'"
                ):
                    install(root)
                self.assertEqual((root / "yuba.lock.json").read_bytes(), locked_before)
                updated = install(root, update=True)
                self.assertEqual(
                    updated["dependencies"]["alpha"]["dependencies"]["shared"][
                        "resolved"
                    ]["version"],
                    "1.2.0",
                )
                self.assertEqual(
                    updated["dependencies"]["beta"]["dependencies"]["shared"][
                        "resolved"
                    ]["version"],
                    "1.2.0",
                )
                check(root)

    def test_metadata_validation_cache_refresh_offline_and_shared_artifacts(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            digest = registry.add_package("widget", "1.0.0")
            root = registry_project(
                directory, {"widget": {"registry": "^1.0.0"}}, name="project-one"
            )
            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                install(root)
                check(root)
                registry.clear_requests()
                install(root, update=True)
                self.assertTrue(
                    any(etag for name, etag in registry.metadata_requests if name == "widget")
                )
                self.assertEqual(registry.artifact_requests, [])

            missing = registry_project(
                directory, {"missing": {"registry": "*"}}, name="offline-missing"
            )
            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                with self.assertRaisesRegex(
                    PackageError, "not cached for offline resolution"
                ):
                    install(missing, offline=True)

            shutil.rmtree(root / ".yuba" / "packages")
            with isolated_environment(
                directory,
                YUBAPKG_REGISTRY_URL=registry.endpoint,
                YUBAPKG_CACHE_DIR="",
            ):
                install(root, offline=True)
                check(root)

            shared_path = (
                Path(directory) / "shared-cache" / "artifacts" / f"{digest}.tar.gz"
            )
            self.assertTrue(shared_path.is_file())
            second = registry_project(
                directory, {"widget": {"registry": "^1.0.0"}}, name="project-two"
            )
            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                registry.clear_requests()
                install(second)
                check(second)
                self.assertEqual(registry.artifact_requests, [])
                self.assertTrue(
                    (second / ".yuba" / "artifacts" / f"{digest}.tar.gz").is_file()
                )

                shared_path.write_bytes(b"corrupt")
                offline_third = registry_project(
                    directory,
                    {"widget": {"registry": "^1.0.0"}},
                    name="project-three",
                )
                shutil.copyfile(
                    root / "yuba.lock.json", offline_third / "yuba.lock.json"
                )
                with self.assertRaisesRegex(
                    PackageError, "Shared cached artifact failed SHA-256"
                ):
                    install(offline_third, offline=True)
                install(offline_third)
                check(offline_third)
                self.assertEqual(
                    hashlib.sha256(shared_path.read_bytes()).hexdigest(), digest
                )

    def test_http_retries_http_errors_timeouts_and_progress(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            registry.add_package("widget", "1.0.0")
            registry.add_package("slow", "1.0.0")
            root = registry_project(
                directory, {"widget": {"registry": "*"}}, name="retries"
            )
            registry.fail_paths["/v1/packages/widget.json"] = [503, 503]
            with isolated_environment(
                directory,
                YUBAPKG_REGISTRY_URL=registry.endpoint,
                YUBAPKG_HTTP_RETRIES="2",
                YUBAPKG_HTTP_BACKOFF="0",
            ):
                progress = []
                install(root, progress=progress.append)
                self.assertGreaterEqual(
                    registry.request_log.count("/v1/packages/widget.json"), 3
                )
                self.assertTrue(any("widget" in message for message in progress))
                self.assertTrue(any("Verified SHA-256" in message for message in progress))

            missing = registry_project(
                directory, {"absent": {"registry": "*"}}, name="missing"
            )
            with isolated_environment(
                directory,
                YUBAPKG_REGISTRY_URL=registry.endpoint,
                YUBAPKG_HTTP_RETRIES="0",
            ):
                with self.assertRaisesRegex(PackageError, r"HTTP 404.*absent\.json"):
                    install(missing)

            registry.always_fail["/v1/packages/private.json"] = 401
            private = registry_project(
                directory, {"private": {"registry": "*"}}, name="private"
            )
            with isolated_environment(
                directory,
                YUBAPKG_REGISTRY_URL=registry.endpoint,
                YUBAPKG_HTTP_RETRIES="0",
            ):
                with self.assertRaisesRegex(
                    PackageError, "authentication is not supported"
                ):
                    install(private)

            registry.add_package("throttled", "1.0.0")
            registry.fail_paths["/v1/packages/throttled.json"] = [429, 503]
            throttled = registry_project(
                directory, {"throttled": {"registry": "*"}}, name="throttled-project"
            )
            with isolated_environment(
                directory,
                YUBAPKG_REGISTRY_URL=registry.endpoint,
                YUBAPKG_HTTP_RETRIES="2",
                YUBAPKG_HTTP_BACKOFF="0",
            ):
                install(throttled)
                self.assertGreaterEqual(
                    registry.request_log.count("/v1/packages/throttled.json"), 3
                )

            registry.always_fail["/v1/packages/forbidden.json"] = 403
            forbidden = registry_project(
                directory, {"forbidden": {"registry": "*"}}, name="forbidden-project"
            )
            with isolated_environment(
                directory,
                YUBAPKG_REGISTRY_URL=registry.endpoint,
                YUBAPKG_HTTP_RETRIES="0",
            ):
                with self.assertRaisesRegex(
                    PackageError, "HTTP 403.*authentication is not supported"
                ):
                    install(forbidden)

            registry.delays["/v1/packages/slow.json"] = 0.5
            slow = registry_project(
                directory, {"slow": {"registry": "*"}}, name="slow-project"
            )
            with isolated_environment(
                directory,
                YUBAPKG_REGISTRY_URL=registry.endpoint,
                YUBAPKG_HTTP_TIMEOUT="0.05",
                YUBAPKG_HTTP_RETRIES="0",
            ):
                with self.assertRaisesRegex(PackageError, "timed out after 0.05s"):
                    install(slow)

    def test_concurrent_installs_and_interrupted_reinstall_recovery(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            digest = registry.add_package("widget", "1.0.0")
            project_a = registry_project(
                directory, {"widget": {"registry": "*"}}, name="concurrent-a"
            )
            project_b = registry_project(
                directory, {"widget": {"registry": "*"}}, name="concurrent-b"
            )
            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    first, second = list(
                        pool.map(install, (project_a, project_b))
                    )
                self.assertEqual(
                    first["dependencies"]["widget"]["resolved"]["sha256"], digest
                )
                self.assertEqual(
                    second["dependencies"]["widget"]["resolved"]["sha256"], digest
                )
                check(project_a)
                check(project_b)
                shared_path = (
                    Path(directory) / "shared-cache" / "artifacts" / f"{digest}.tar.gz"
                )
                self.assertEqual(
                    hashlib.sha256(shared_path.read_bytes()).hexdigest(), digest
                )

                project_c = registry_project(
                    directory, {"widget": {"registry": "*"}}, name="concurrent-c"
                )
                with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                    futures = [pool.submit(install, project_c) for _ in range(3)]
                    for future in futures:
                        self.assertEqual(
                            future.result()["dependencies"]["widget"]["resolved"][
                                "sha256"
                            ],
                            digest,
                        )
                check(project_c)
                packages = project_c / ".yuba" / "packages"
                self.assertEqual(list(packages.glob(".widget.install.*")), [])
                self.assertEqual(list(packages.glob(".widget.previous.*")), [])

                destination = packages / "widget"
                backup = packages / ".widget.previous.crash"
                os.replace(destination, backup)
                stale = packages / ".widget.install.crash"
                stale.mkdir()
                (stale / "partial").write_text("partial", encoding="utf-8")
                registry.clear_requests()
                install(project_c, offline=True)
                self.assertTrue(destination.is_dir())
                self.assertFalse(backup.exists())
                self.assertFalse(stale.exists())
                self.assertEqual(registry.request_log, [])
                check(project_c)

    def test_malformed_archives_limits_and_truncated_download_retry(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            registry.add_package("broken", "1.0.0", archive_bytes=b"not a gzip archive")
            root = registry_project(
                directory, {"broken": {"registry": "*"}}, name="broken-project"
            )
            with isolated_environment(
                directory,
                YUBAPKG_REGISTRY_URL=registry.endpoint,
                YUBAPKG_HTTP_RETRIES="0",
            ):
                with self.assertRaisesRegex(PackageError, "Cannot extract registry artifact"):
                    install(root)
            self.assertFalse(
                (root / ".yuba" / "packages" / "broken").exists()
            )

            collision = package_archive(
                "collision", "1.0.0", files={"Main.yl": b"text output \"case\"\n"}
            )
            registry.add_package(
                "collision", "1.0.0", archive_bytes=collision
            )
            collision_root = registry_project(
                directory, {"collision": {"registry": "*"}}, name="collision-project"
            )
            with isolated_environment(
                directory,
                YUBAPKG_REGISTRY_URL=registry.endpoint,
                YUBAPKG_HTTP_RETRIES="0",
            ):
                with self.assertRaisesRegex(PackageError, "unsafe archive entry"):
                    install(collision_root)

            symlink_payload = io.BytesIO()
            with tarfile.open(fileobj=symlink_payload, mode="w:gz") as archive:
                manifest = json.dumps(
                    {
                        "name": "linked",
                        "version": "1.0.0",
                        "entry": "main.yl",
                        "yubalang": "1.3",
                        "dependencies": {},
                    }
                ).encode("utf-8")
                for filename, data in (
                    ("yuba.json", manifest),
                    ("main.yl", b'text output "ok"\n'),
                ):
                    member = tarfile.TarInfo(filename)
                    member.size = len(data)
                    archive.addfile(member, io.BytesIO(data))
                link = tarfile.TarInfo("link")
                link.type = tarfile.SYMTYPE
                link.linkname = "yuba.json"
                archive.addfile(link)
            registry.add_package(
                "linked", "1.0.0", archive_bytes=symlink_payload.getvalue()
            )
            linked_root = registry_project(
                directory, {"linked": {"registry": "*"}}, name="linked-project"
            )
            with isolated_environment(
                directory,
                YUBAPKG_REGISTRY_URL=registry.endpoint,
                YUBAPKG_HTTP_RETRIES="0",
            ):
                with self.assertRaisesRegex(PackageError, "unsafe archive entry"):
                    install(linked_root)

            registry.add_package(
                "truncated",
                "1.0.0",
                files={"extra.txt": b"x" * 1024},
            )
            registry.truncate_once.add("truncated-1.0.0.tar.gz")
            truncated_root = registry_project(
                directory,
                {"truncated": {"registry": "*"}},
                name="truncated-project",
            )
            with isolated_environment(
                directory,
                YUBAPKG_REGISTRY_URL=registry.endpoint,
                YUBAPKG_HTTP_RETRIES="1",
                YUBAPKG_HTTP_BACKOFF="0",
            ):
                registry.clear_requests()
                install(truncated_root)
                check(truncated_root)
                self.assertGreaterEqual(
                    registry.artifact_requests.count("truncated-1.0.0.tar.gz"), 2
                )

            registry.add_package("oversized", "1.0.0")
            oversized_root = registry_project(
                directory, {"oversized": {"registry": "*"}}, name="oversized-project"
            )
            with isolated_environment(
                directory,
                YUBAPKG_REGISTRY_URL=registry.endpoint,
                YUBAPKG_HTTP_RETRIES="0",
            ), patch("pkg.registry.MAX_EXPANDED_BYTES", 16):
                with self.assertRaisesRegex(PackageError, "expands beyond"):
                    install(oversized_root)

    def test_mirror_fallback_keeps_lockfile_artifact_identity(self):
        with RegistryServer() as primary, RegistryServer() as mirror, tempfile.TemporaryDirectory() as directory:
            digest = mirror.add_package("widget", "1.0.0")
            widget_metadata = mirror.metadata["widget"]
            primary.metadata["widget"] = widget_metadata
            mirror.add_package("mirroronly", "2.0.0")
            root = registry_project(
                directory, {"widget": {"registry": "*"}}, name="mirror-project"
            )
            with isolated_environment(
                directory,
                YUBAPKG_REGISTRY_URL=primary.endpoint,
                YUBAPKG_REGISTRY_MIRRORS=mirror.endpoint,
            ):
                lock = install(root)
                resolved = lock["dependencies"]["widget"]["resolved"]
                self.assertEqual(resolved["registry"], primary.endpoint)
                self.assertEqual(resolved["sha256"], digest)
                self.assertIn("widget-1.0.0.tar.gz", mirror.artifact_requests)
                self.assertTrue(
                    any(path.startswith("/artifacts/") for path in primary.request_log)
                )
                check(root)

                second = registry_project(
                    directory, {"mirroronly": {"registry": "*"}}, name="mirror-metadata"
                )
                lock_two = install(second)
                self.assertEqual(
                    lock_two["dependencies"]["mirroronly"]["resolved"]["registry"],
                    primary.endpoint,
                )
                check(second)

    def test_prefetch_concurrency_and_request_count_targets(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            for name in ("alpha", "beta", "gamma", "delta", "epsilon"):
                registry.add_package(name, "1.0.0")
            registry.track_metadata_concurrency = True
            registry.metadata_delay = 0.15
            root = registry_project(
                directory,
                {
                    "alpha": {"registry": "*"},
                    "beta": {"registry": "*"},
                    "gamma": {"registry": "*"},
                },
                name="parallel",
            )
            with isolated_environment(
                directory,
                YUBAPKG_REGISTRY_URL=registry.endpoint,
                YUBAPKG_CONCURRENCY="3",
            ):
                install(root)
                self.assertGreaterEqual(registry.max_active_metadata, 2)
                self.assertLessEqual(registry.max_active_metadata, 3)
                self.assertEqual(
                    sorted(name for name, _ in registry.metadata_requests),
                    ["alpha", "beta", "gamma"],
                )
                check(root)

            registry.clear_requests()
            sequential = registry_project(
                directory,
                {"delta": {"registry": "*"}, "epsilon": {"registry": "*"}},
                name="sequential",
            )
            with isolated_environment(
                directory,
                YUBAPKG_REGISTRY_URL=registry.endpoint,
                YUBAPKG_CONCURRENCY="1",
            ):
                install(sequential)
                self.assertEqual(registry.max_active_metadata, 1)
                self.assertEqual(
                    sorted(name for name, _ in registry.metadata_requests),
                    ["delta", "epsilon"],
                )

            registry.track_metadata_concurrency = False
            registry.metadata_delay = 0.0
            registry.clear_requests()
            with isolated_environment(
                directory, YUBAPKG_REGISTRY_URL=registry.endpoint
            ):
                install(root)
                self.assertEqual(registry.request_log, [])
                shutil.rmtree(root / ".yuba" / "packages")
                install(root, offline=True)
                self.assertEqual(registry.request_log, [])
                check(root)

    def test_registry_selection_skips_yanked_incompatible_and_prerelease_versions(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            registry.add_package("select", "1.0.0", yubalang="1.2")
            registry.add_package(
                "select", "1.1.0", metadata_overrides={"yanked": True}
            )
            registry.add_package("select", "1.2.0")
            registry.add_package("select", "1.3.0-beta")
            root = registry_project(
                directory, {"select": {"registry": "^1.0.0"}}, name="stable"
            )
            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                stable = install(root)
                self.assertEqual(
                    stable["dependencies"]["select"]["resolved"]["version"], "1.2.0"
                )
            prerelease_root = registry_project(
                directory,
                {"select": {"registry": ">=1.3.0-beta"}},
                name="prerelease",
            )
            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                prerelease = install(prerelease_root)
                self.assertEqual(
                    prerelease["dependencies"]["select"]["resolved"]["version"],
                    "1.3.0-beta",
                )
            impossible = registry_project(
                directory, {"select": {"registry": "^9.0.0"}}, name="impossible"
            )
            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                with self.assertRaises(PackageError) as caught:
                    install(impossible)
            self.assertIn("Available versions: 1.3.0-beta, 1.2.0, 1.1.0, 1.0.0", str(caught.exception))
            self.assertIn("impossible -> select", str(caught.exception))

    def test_registry_artifact_metadata_mismatch_and_dependency_cycle(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            registry.add_package(
                "liar",
                "1.0.0",
                yubalang="1.2",
                metadata_overrides={"yubalang": ["1.3"]},
            )
            liar_root = registry_project(
                directory, {"liar": {"registry": "*"}}, name="liar-project"
            )
            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                with self.assertRaisesRegex(PackageError, "metadata claims YubaLANG 1.3"):
                    install(liar_root)

            registry.add_package("cycle-a", "1.0.0", {"cycle-b": {"registry": "*"}})
            registry.add_package("cycle-b", "1.0.0", {"cycle-a": {"registry": "*"}})
            cycle_root = registry_project(
                directory, {"cycle-a": {"registry": "*"}}, name="cycle-project"
            )
            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                with self.assertRaises(PackageError) as caught:
                    install(cycle_root)
            self.assertIn(
                "Dependency cycle detected: cycle-project -> cycle-a -> cycle-b -> cycle-a",
                str(caught.exception),
            )

    def test_duplicate_package_name_across_path_and_registry_sources(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            registry.add_package("shared", "1.0.0")
            registry.add_package(
                "wrapper", "1.0.0", {"shared": {"registry": "*"}}
            )
            local = Path(directory) / "shared-local"
            local.mkdir()
            (local / "yuba.json").write_text(
                json.dumps(
                    {
                        "name": "shared",
                        "version": "9.9.9",
                        "entry": "main.yl",
                        "yubalang": "1.3",
                        "dependencies": {},
                    }
                ),
                encoding="utf-8",
            )
            (local / "main.yl").write_text('text output "local"\n', encoding="utf-8")
            root = registry_project(
                directory,
                {
                    "wrapper": {"registry": "*"},
                    "shared": {"path": "../shared-local"},
                },
                name="mixed",
            )
            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                with self.assertRaises(PackageError) as caught:
                    install(root)
            message = str(caught.exception)
            self.assertIn("different sources", message)
            self.assertIn("mixed -> wrapper -> shared", message)
            self.assertIn("mixed -> shared", message)

    def test_offline_missing_artifact_corrupt_local_cache_and_disabled_shared_cache(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            digest = registry.add_package("widget", "1.0.0")
            root = registry_project(
                directory, {"widget": {"registry": "*"}}, name="offline-artifact"
            )
            with isolated_environment(
                directory,
                YUBAPKG_REGISTRY_URL=registry.endpoint,
                YUBAPKG_CACHE_DIR="",
            ):
                install(root)
                shared = Path(directory) / "shared-cache"
                self.assertFalse(shared.exists())
                shutil.rmtree(root / ".yuba" / "packages")
                (root / ".yuba" / "artifacts" / f"{digest}.tar.gz").unlink()
                with self.assertRaisesRegex(
                    PackageError, "is not cached for offline installation"
                ):
                    install(root, offline=True)

                install(root)
                artifact = root / ".yuba" / "artifacts" / f"{digest}.tar.gz"
                artifact.write_bytes(b"corrupt")
                with self.assertRaisesRegex(
                    PackageError, "Cached registry artifact has an invalid SHA-256"
                ):
                    install(root)
                with self.assertRaisesRegex(
                    PackageError, "failed SHA-256 verification"
                ):
                    check(root)
                registry.clear_requests()
                artifact.unlink()
                install(root)
                self.assertGreater(len(registry.request_log), 0)
                check(root)

    def test_registry_configuration_precedence_validation_and_global_scope(self):
        from pkg.registry import (
            configured_registry_mirrors,
            configured_registry_url,
            registry_mirrors,
            registry_url,
            set_registry_mirrors,
            set_registry_url,
        )

        with tempfile.TemporaryDirectory() as directory:
            root = initialize_project(Path(directory) / "project")
            global_base = Path(directory) / "global"
            global_env = (
                {"APPDATA": str(global_base)}
                if os.name == "nt"
                else {"XDG_CONFIG_HOME": str(global_base)}
            )
            with isolated_environment(directory, **global_env):
                set_registry_url("https://global.example", global_config=True)
                set_registry_mirrors(
                    ["https://global-mirror.example"], global_config=True
                )
                self.assertEqual(
                    configured_registry_url(None, global_config=True),
                    "https://global.example",
                )
                self.assertEqual(
                    configured_registry_mirrors(None, global_config=True),
                    ["https://global-mirror.example"],
                )
                self.assertIsNone(configured_registry_url(root))
                self.assertIsNone(configured_registry_mirrors(root))
                self.assertEqual(
                    registry_url(root=root), "https://global.example"
                )
                self.assertEqual(
                    registry_mirrors(root), ["https://global-mirror.example"]
                )
                set_registry_url("https://project.example", root=root)
                set_registry_mirrors(["https://project-mirror.example"], root=root)
                self.assertEqual(
                    registry_url(root=root), "https://project.example"
                )
                self.assertEqual(
                    registry_mirrors(root), ["https://project-mirror.example"]
                )
                with isolated_environment(
                    directory,
                    YUBAPKG_REGISTRY_URL="https://env.example",
                    YUBAPKG_REGISTRY_MIRRORS="",
                    **global_env,
                ):
                    self.assertEqual(registry_url(root=root), "https://env.example")
                    self.assertEqual(registry_mirrors(root), [])
                config_path = root / "yubapkg.config.json"
                config = json.loads(config_path.read_text(encoding="utf-8"))
                config["unexpected"] = True
                config_path.write_text(json.dumps(config), encoding="utf-8")
                with self.assertRaisesRegex(PackageError, "malformed"):
                    configured_registry_url(root)
                with self.assertRaisesRegex(PackageError, "must use HTTPS"):
                    registry_url("http://public.example")

    def test_cli_end_to_end_registry_project_workflow(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            registry.add_package(
                "leaf", "1.0.0"
            )
            registry.add_package(
                "widget", "1.0.0", {"leaf": {"registry": "^1.0.0"}}
            )
            registry.add_package(
                "widget", "1.1.0", {"leaf": {"registry": "^1.0.0"}}
            )
            registry.search_index = json.dumps(
                {
                    "schema_version": 1,
                    "packages": [
                        {"name": "widget", "description": "Widget helpers"}
                    ],
                }
            ).encode("utf-8")
            root = initialize_project(Path(directory) / "app")
            with isolated_environment(directory, YUBAPKG_REGISTRY_URL=registry.endpoint):
                with patch("pathlib.Path.cwd", return_value=root):
                    errors = io.StringIO()
                    stdout = io.StringIO()
                    with contextlib.redirect_stderr(errors), contextlib.redirect_stdout(stdout):
                        self.assertEqual(
                            main(
                                [
                                    "package",
                                    "add",
                                    "widget",
                                    "--registry",
                                    "^1.0.0",
                                ]
                            ),
                            0,
                        )
                    self.assertIn("yubapkg: Fetching metadata for 'widget'", errors.getvalue())
                    self.assertIn("Added dependency 'widget'.", stdout.getvalue())

                    outputs = {}
                    for command, expected in (
                        (["package", "list"], "widget: ^1.0.0"),
                        (["package", "tree"], "widget 1.1.0 [registry]"),
                        (["package", "check"], "consistent"),
                        (["package", "search", "widget"], "Widget helpers"),
                        (["package", "info", "widget"], "1.1.0:"),
                        (["package", "install", "--frozen"], "consistent"),
                        (["package", "install", "--offline"], "installed"),
                    ):
                        buffer = io.StringIO()
                        with contextlib.redirect_stdout(buffer):
                            self.assertEqual(main(command), 0)
                        outputs[tuple(command)] = buffer.getvalue()
                        self.assertIn(expected, buffer.getvalue())
                    self.assertIn("leaf 1.0.0 [registry]", outputs[("package", "tree")])

                    registry.add_package(
                        "widget", "1.2.0", {"leaf": {"registry": "^1.0.0"}}
                    )
                    outdated = io.StringIO()
                    with contextlib.redirect_stdout(outdated):
                        self.assertEqual(main(["package", "outdated"]), 0)
                    self.assertIn("widget 1.1.0 -> 1.2.0", outdated.getvalue())
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(main(["package", "update", "widget"]), 0)
                        self.assertEqual(main(["package", "install", "--frozen"]), 0)
                    lock = json.loads(
                        (root / "yuba.lock.json").read_text(encoding="utf-8")
                    )
                    self.assertEqual(
                        lock["dependencies"]["widget"]["resolved"]["version"],
                        "1.2.0",
                    )

    def test_packed_archive_roundtrips_registry_install(self):
        with RegistryServer() as registry, tempfile.TemporaryDirectory() as directory:
            source = initialize_project(Path(directory) / "sample")
            manifest_path = source / "yuba.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest.update(
                {
                    "description": "Sample packaged release",
                    "license": "MIT",
                    "authors": ["YubaPKG Tests"],
                }
            )
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            (source / "extra.txt").write_text("packaged\n", encoding="utf-8")
            archive = pack_package(source)
            registry.set_metadata(archive.name, archive.metadata)
            registry.artifacts[archive.default_filename] = archive.archive_bytes
            root = registry_project(
                directory, {"sample": {"registry": "^0.1.0"}}, name="consumer"
            )
            with isolated_environment(
                directory, YUBAPKG_REGISTRY_URL=registry.endpoint
            ):
                lock = install(root)
                check(root)
            resolved = lock["dependencies"]["sample"]["resolved"]
            self.assertEqual(resolved["sha256"], archive.sha256)
            self.assertEqual(resolved["tree_sha256"], archive.tree_sha256)
            installed = resolve_dependency(root, "sample")
            self.assertIsNotNone(installed)
            self.assertEqual(
                (installed / "extra.txt").read_text(encoding="utf-8"), "packaged\n"
            )


if __name__ == "__main__":
    unittest.main()
