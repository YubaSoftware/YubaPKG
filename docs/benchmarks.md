# Registry client benchmarks and targets

Run the local benchmark from a checkout with the Python interpreter used for
development:

```powershell
python benchmarks/registry_benchmark.py
python benchmarks/registry_benchmark.py --packages 20 --repeats 5
```

The benchmark starts a loopback HTTP registry with `--packages` independent
packages and measures four phases:

1. **cold**: new project, no lockfile, empty project/shared caches—solve
   metadata and download/extract every artifact.
2. **warm**: same project with its project metadata/artifact cache populated
   but installed package directories removed—locked restore.
3. **shared**: new project with the copied lockfile sharing the verified
   content-addressed user cache.
4. **offline**: another copied-lockfile project with `--offline` and the
   shared cache.

Request-count targets (asserted by the script):

| Phase | Metadata requests | Artifact requests | Search index requests |
| --- | --- | --- | --- |
| cold (`N` packages) | exactly `N` | exactly `N` | `0` |
| warm | `0` | `0` | `0` |
| shared | `0` | `0` | `0` |
| offline | `0` | `0` | `0` |

The script uses generous default median latency budgets (15 s cold, 5 s warm
per 10 packages) to catch major regressions on loaded CI hosts without making
loopback timing flaky. Use a local release run to compare before/after tuning.

Reference run on Windows with Python 3.14, `--packages 10 --repeats 3`:

| Phase | Median latency | Requests |
| --- | --- | --- |
| cold | 1.241 s | 10 metadata + 10 artifacts = 20 total |
| warm | 0.203 s | 0 |
| shared | 0.309 s | 0 |
| offline | 0.274 s | 0 |

Cold resolution prefetches independent metadata concurrently (bounded by
`YUBAPKG_CONCURRENCY`) and downloads artifacts sequentially. Unit/integration
tests also assert zero-network cached installs and bounded metadata
prefetch concurrency; see `tests/test_registry.py`.
