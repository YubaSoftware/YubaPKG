"""Measure cold and warm registry dependency-restore request counts and latency.

Run from a checkout with:

    python benchmarks/registry_benchmark.py
    python benchmarks/registry_benchmark.py --packages 20 --repeats 5

The benchmark uses a local loopback registry and temporary project/shared-cache
directories. It sets request-count targets and generous latency budgets so it
can also be used as a manual regression check.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TESTS = ROOT / "tests"
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from pkg.core import install  # noqa: E402
from pkg.registry import REGISTRY_ENV, SHARED_CACHE_ENV  # noqa: E402
from support import RegistryServer  # noqa: E402


def make_project(directory: Path, name: str, package_names: list[str]) -> Path:
    root = directory / name
    root.mkdir(parents=True)
    (root / "yuba.json").write_text(
        json.dumps(
            {
                "name": name,
                "version": "0.1.0",
                "entry": "main.yl",
                "yubalang": "1.3",
                "dependencies": {
                    package: {"registry": "^1.0.0"} for package in package_names
                },
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    (root / "main.yl").write_text('text output "benchmark"\n', encoding="utf-8")
    return root


@contextlib.contextmanager
def environment(directory: Path, endpoint: str):
    values = dict(os.environ)
    values.update(
        {
            REGISTRY_ENV: endpoint,
            SHARED_CACHE_ENV: str(directory / "shared-cache"),
            "YUBAPKG_HTTP_RETRIES": "0",
            "YUBAPKG_CONCURRENCY": "4",
        }
    )
    with patch.dict(os.environ, values, clear=True):
        yield


def count_requests(registry: RegistryServer) -> dict[str, int]:
    metadata = sum(
        1 for path in registry.request_log if path.startswith("/v1/packages/")
    )
    artifacts = sum(
        1 for path in registry.request_log if path.startswith("/artifacts/")
    )
    search = sum(1 for path in registry.request_log if path == "/v1/search.json")
    return {
        "metadata": metadata,
        "artifacts": artifacts,
        "search": search,
        "total": len(registry.request_log),
    }


def one_run(package_count: int) -> dict[str, object]:
    package_names = [f"bench{index:02d}" for index in range(package_count)]
    with tempfile.TemporaryDirectory() as directory_value:
        directory = Path(directory_value)
        with RegistryServer() as registry:
            for name in package_names:
                registry.add_package(name, "1.0.0")
            with environment(directory, registry.endpoint):
                cold = make_project(directory, "cold", package_names)
                registry.clear_requests()
                started = time.perf_counter()
                install(cold)
                cold_latency = time.perf_counter() - started
                cold_requests = count_requests(registry)

                shutil.rmtree(cold / ".yuba" / "packages")
                registry.clear_requests()
                started = time.perf_counter()
                install(cold)
                warm_latency = time.perf_counter() - started
                warm_requests = count_requests(registry)

                shared = make_project(directory, "shared", package_names)
                shutil.copyfile(cold / "yuba.lock.json", shared / "yuba.lock.json")
                registry.clear_requests()
                started = time.perf_counter()
                install(shared)
                shared_latency = time.perf_counter() - started
                shared_requests = count_requests(registry)

                offline = make_project(directory, "offline", package_names)
                shutil.copyfile(cold / "yuba.lock.json", offline / "yuba.lock.json")
                registry.clear_requests()
                started = time.perf_counter()
                install(offline, offline=True)
                offline_latency = time.perf_counter() - started
                offline_requests = count_requests(registry)

    return {
        "cold": (cold_latency, cold_requests),
        "warm": (warm_latency, warm_requests),
        "shared": (shared_latency, shared_requests),
        "offline": (offline_latency, offline_requests),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packages", type=int, default=10)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--cold-budget", type=float, default=15.0)
    parser.add_argument("--warm-budget", type=float, default=5.0)
    arguments = parser.parse_args()
    if arguments.packages < 1 or arguments.repeats < 1:
        parser.error("--packages and --repeats must be positive")

    runs = [one_run(arguments.packages) for _ in range(arguments.repeats)]
    failures: list[str] = []
    print(
        f"Registry benchmark: {arguments.packages} packages, "
        f"{arguments.repeats} repeat(s), loopback HTTP registry"
    )
    targets = {
        "cold": (
            {"metadata": arguments.packages, "artifacts": arguments.packages, "search": 0},
            arguments.cold_budget,
        ),
        "warm": ({"metadata": 0, "artifacts": 0, "search": 0}, arguments.warm_budget),
        "shared": ({"metadata": 0, "artifacts": 0, "search": 0}, arguments.warm_budget),
        "offline": ({"metadata": 0, "artifacts": 0, "search": 0}, arguments.warm_budget),
    }
    for phase, (count_targets, latency_budget) in targets.items():
        latencies = [run[phase][0] for run in runs]
        request_counts = [run[phase][1] for run in runs]
        median_latency = statistics.median(latencies)
        max_requests = {
            key: max(count[key] for count in request_counts)
            for key in ("metadata", "artifacts", "search", "total")
        }
        print(
            f"{phase:7s}: median {median_latency:.3f}s "
            f"(budget {latency_budget:g}s), requests {max_requests}"
        )
        if median_latency > latency_budget:
            failures.append(
                f"{phase} median latency {median_latency:.3f}s exceeds {latency_budget:g}s"
            )
        for key, expected in count_targets.items():
            if max_requests[key] > expected:
                failures.append(
                    f"{phase} {key} requests {max_requests[key]} exceed target {expected}"
                )
    if failures:
        for failure in failures:
            print(f"FAIL: {failure}", file=sys.stderr)
        return 1
    print("All request-count targets and latency budgets passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
