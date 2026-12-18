"""Static HTTPS registry protocol and verified package archive handling."""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import shutil
import tarfile
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator, Sequence

from .core import (
    MANIFEST_NAME,
    PackageError,
    _WINDOWS_RESERVED_NAMES,
    _validate_name,
    read_manifest,
    resolve_entry,
)
from .semver import Version


REGISTRY_ENV = "YUBAPKG_REGISTRY_URL"
MIRRORS_ENV = "YUBAPKG_REGISTRY_MIRRORS"
SHARED_CACHE_ENV = "YUBAPKG_CACHE_DIR"
TIMEOUT_ENV = "YUBAPKG_HTTP_TIMEOUT"
RETRIES_ENV = "YUBAPKG_HTTP_RETRIES"
BACKOFF_ENV = "YUBAPKG_HTTP_BACKOFF"
CONCURRENCY_ENV = "YUBAPKG_CONCURRENCY"
LOCK_TIMEOUT_ENV = "YUBAPKG_LOCK_TIMEOUT"
MAX_METADATA_BYTES = 4 * 1024 * 1024
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
MAX_EXPANDED_BYTES = 256 * 1024 * 1024
MAX_ARCHIVE_FILES = 20_000
HTTP_TIMEOUT = 15
DEFAULT_RETRIES = 3
DEFAULT_BACKOFF = 0.25
DEFAULT_CONCURRENCY = 4
MAX_CONCURRENCY = 16
DEFAULT_LOCK_TIMEOUT = 60
RETRYABLE_HTTP_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})
SUPPORTED_YUBALANG = frozenset({"1.2", "1.3"})
_CONFIG_KEYS = frozenset({"registry_url", "mirrors"})
_cache_state_guard = threading.Lock()
_cache_rlocks: dict[str, threading.RLock] = {}
_cache_depths: dict[tuple[str, int], int] = {}


def _env_number(
    name: str,
    default: float,
    *,
    minimum: float,
    maximum: float,
    integer: bool = False,
) -> float | int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return int(default) if integer else default
    try:
        value = int(raw) if integer else float(raw)
    except ValueError as error:
        raise PackageError(f"{name} must be a number.") from error
    if value != value or value < minimum or value > maximum:
        raise PackageError(f"{name} must be between {minimum} and {maximum}.")
    return value


def http_timeout() -> float:
    return float(_env_number(TIMEOUT_ENV, HTTP_TIMEOUT, minimum=0.01, maximum=300))


def http_retries() -> int:
    return int(_env_number(RETRIES_ENV, DEFAULT_RETRIES, minimum=0, maximum=10, integer=True))


def http_backoff() -> float:
    return float(_env_number(BACKOFF_ENV, DEFAULT_BACKOFF, minimum=0.0, maximum=30))


def concurrency_limit() -> int:
    return int(
        _env_number(
            CONCURRENCY_ENV,
            DEFAULT_CONCURRENCY,
            minimum=1,
            maximum=MAX_CONCURRENCY,
            integer=True,
        )
    )


def _lock_timeout() -> float:
    return float(
        _env_number(LOCK_TIMEOUT_ENV, DEFAULT_LOCK_TIMEOUT, minimum=0.1, maximum=600)
    )


def _shared_cache_dir() -> Path | None:
    raw = os.environ.get(SHARED_CACHE_ENV)
    if raw is not None:
        if not raw.strip():
            return None
        return Path(raw).expanduser()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return base / "YubaPKG" / "cache"
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "yubapkg"


def _global_config_path() -> Path:
    if os.name == "nt":
        base = Path(
            os.environ.get("APPDATA")
            or Path.home() / "AppData" / "Roaming"
        )
        return base / "YubaPKG" / "config.json"
    base = Path(
        os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    )
    return base / "yubapkg" / "config.json"


def _load_config(path: Path) -> dict[str, Any] | None:
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise PackageError(f"Cannot read registry configuration '{path}': {error}") from error
    if not isinstance(config, dict) or set(config) - _CONFIG_KEYS:
        raise PackageError(f"Registry configuration '{path}' is malformed.")
    normalized: dict[str, Any] = {}
    if "registry_url" in config:
        value = config["registry_url"]
        if not isinstance(value, str) or not value:
            raise PackageError(f"Registry configuration '{path}' is malformed.")
        normalized["registry_url"] = registry_url(value)
    if "mirrors" in config:
        mirrors = config["mirrors"]
        if not isinstance(mirrors, list) or any(
            not isinstance(item, str) or not item for item in mirrors
        ):
            raise PackageError(f"Registry configuration '{path}' is malformed.")
        normalized["mirrors"] = [registry_url(item) for item in mirrors]
    if not normalized:
        raise PackageError(f"Registry configuration '{path}' is malformed.")
    return normalized


def _config_layer(root: Path | None, global_config: bool) -> dict[str, Any] | None:
    if global_config:
        path = _global_config_path()
    else:
        if root is None:
            return None
        path = root / "yubapkg.config.json"
    return _load_config(path)


def registry_url(value: str | None = None, root: Path | None = None) -> str:
    if value == "":
        raise PackageError("Registry URL must not be empty.")
    endpoint = value
    if endpoint is None:
        endpoint = os.environ.get(REGISTRY_ENV)
    if endpoint is None:
        project = _config_layer(root, global_config=False)
        endpoint = project.get("registry_url") if project else None
    if endpoint is None:
        user = _config_layer(None, global_config=True)
        endpoint = user.get("registry_url") if user else None
    if not isinstance(endpoint, str) or not endpoint:
        raise PackageError(
            f"Registry dependencies require {REGISTRY_ENV} to name the trusted "
            "registry HTTPS base URL."
        )
    if endpoint != endpoint.strip() or any(
        ord(char) < 32 or ord(char) == 127 for char in endpoint
    ):
        raise PackageError("Registry URL must not contain whitespace or control characters.")
    try:
        parsed = urllib.parse.urlsplit(endpoint)
        parsed.port
    except ValueError as error:
        raise PackageError(f"Registry URL is invalid: {error}") from error
    if (
        parsed.scheme not in ("https", "http")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise PackageError(
            "Registry URL must be an HTTP(S) base URL without credentials, "
            "query, or fragment."
        )
    if parsed.scheme != "https" and parsed.hostname not in (
        "localhost",
        "127.0.0.1",
        "::1",
    ):
        raise PackageError("Registry connections must use HTTPS.")
    return endpoint.rstrip("/")


def _validated_mirrors(values: Sequence[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = registry_url(value.strip())
        key = normalized.casefold()
        if key not in seen:
            seen.add(key)
            result.append(normalized)
    return result


def registry_mirrors(root: Path | None = None) -> list[str]:
    if MIRRORS_ENV in os.environ:
        raw = os.environ[MIRRORS_ENV]
        if not raw.strip():
            return []
        return _validated_mirrors([item for item in raw.split(",") if item.strip()])
    project = _config_layer(root, global_config=False)
    if project is not None and "mirrors" in project:
        return list(project["mirrors"])
    user = _config_layer(None, global_config=True)
    if user is not None and "mirrors" in user:
        return list(user["mirrors"])
    return []


def configured_registry_mirrors(
    root: Path | None = None, global_config: bool = False
) -> list[str] | None:
    config = _config_layer(root, global_config)
    if config is None or "mirrors" not in config:
        return None
    return list(config["mirrors"])


def configured_registry_url(
    root: Path | None = None, global_config: bool = False
) -> str | None:
    config = _config_layer(root, global_config)
    if config is None:
        return None
    value = config.get("registry_url")
    if value is None:
        return None
    return registry_url(value)


def _write_config(
    path: Path,
    config: dict[str, Any],
) -> Path:
    try:
        if not config:
            path.unlink(missing_ok=True)
        else:
            _atomic_write(
                path,
                (json.dumps(config, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            )
    except OSError as error:
        raise PackageError(f"Cannot update registry configuration '{path}': {error}") from error
    return path


def set_registry_url(
    value: str | None,
    root: Path | None = None,
    global_config: bool = False,
) -> Path:
    if not global_config and root is None:
        raise PackageError("Project registry configuration requires a project manifest.")
    if value is not None:
        value = registry_url(value)
    path = _global_config_path() if global_config else root / "yubapkg.config.json"
    existing = _load_config(path) or {}
    if value is None:
        existing.pop("registry_url", None)
    else:
        existing["registry_url"] = value
    return _write_config(path, existing)


def set_registry_mirrors(
    values: list[str] | None,
    root: Path | None = None,
    global_config: bool = False,
) -> Path:
    if not global_config and root is None:
        raise PackageError("Project registry configuration requires a project manifest.")
    path = _global_config_path() if global_config else root / "yubapkg.config.json"
    existing = _load_config(path) or {}
    if values is None:
        existing.pop("mirrors", None)
    else:
        existing["mirrors"] = _validated_mirrors(values)
        if not existing["mirrors"]:
            existing.pop("mirrors", None)
    return _write_config(path, existing)


class _FileLock:
    def __init__(self, timeout: float) -> None:
        self.timeout = timeout

    def acquire(self, handle: Any, path: Path) -> None:
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError as error:
                if time.monotonic() >= deadline:
                    raise PackageError(
                        f"Timed out after {self.timeout:g}s waiting for cache lock '{path}'."
                    ) from error
                time.sleep(0.05)

    def release(self, handle: Any) -> None:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass


@contextlib.contextmanager
def cache_lock(root: Path) -> Iterator[None]:
    """Serialize cache and installation mutations for one project safely."""
    canonical = str(root.resolve())
    with _cache_state_guard:
        rlock = _cache_rlocks.setdefault(canonical, threading.RLock())
    rlock.acquire()
    key = (canonical, threading.get_ident())
    handle: Any = None
    try:
        with _cache_state_guard:
            depth = _cache_depths.get(key, 0)
        if depth == 0:
            lock_path = root.resolve() / ".yuba" / ".cache.lock"
            try:
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                handle = lock_path.open("a+b")
                if os.name == "nt":
                    handle.seek(0, os.SEEK_END)
                    if handle.tell() == 0:
                        handle.write(b"\0")
                        handle.flush()
                _FileLock(_lock_timeout()).acquire(handle, lock_path)
            except OSError as error:
                if handle is not None:
                    handle.close()
                raise PackageError(
                    f"Cannot acquire project cache lock '{lock_path}': {error}"
                ) from error
        with _cache_state_guard:
            _cache_depths[key] = depth + 1
        try:
            yield
        finally:
            with _cache_state_guard:
                remaining = _cache_depths.get(key, 1) - 1
                if remaining <= 0:
                    _cache_depths.pop(key, None)
                else:
                    _cache_depths[key] = remaining
            if remaining <= 0 and handle is not None:
                _FileLock(_lock_timeout()).release(handle)
                handle.close()
    finally:
        rlock.release()


def _candidate_endpoints(endpoint: str, mirrors: Sequence[str] = ()) -> list[str]:
    result = [registry_url(endpoint)]
    seen = {result[0].casefold()}
    for mirror in mirrors:
        normalized = registry_url(mirror)
        if normalized.casefold() not in seen:
            seen.add(normalized.casefold())
            result.append(normalized)
    return result


def search_registry(
    endpoint: str,
    query: str = "",
    mirrors: Sequence[str] = (),
) -> list[dict[str, str]]:
    last_error: PackageError | None = None
    index: Any = None
    endpoints = _candidate_endpoints(endpoint, mirrors)
    for candidate in endpoints:
        url = f"{candidate}/v1/search.json"
        try:
            data, _ = _read_response(url, {"Accept": "application/json"}, MAX_METADATA_BYTES)
        except PackageError as error:
            last_error = error
            continue
        try:
            index = json.loads(data.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as error:
            raise PackageError(f"Registry search index is invalid: {error}") from error
        break
    if index is None:
        if len(endpoints) == 1 and last_error is not None:
            raise last_error
        raise PackageError(f"Cannot fetch registry search index: {last_error}") from last_error
    if (
        not isinstance(index, dict)
        or isinstance(index.get("schema_version"), bool)
        or index.get("schema_version") != 1
        or not isinstance(index.get("packages"), list)
    ):
        raise PackageError("Registry search index has an unsupported schema.")
    results: list[dict[str, str]] = []
    folded_query = query.casefold()
    seen: set[str] = set()
    for package in index["packages"]:
        if (
            not isinstance(package, dict)
            or not isinstance(package.get("name"), str)
            or not package["name"]
            or ("description" in package and not isinstance(package["description"], str))
        ):
            raise PackageError("Registry search index contains a malformed package.")
        name = package["name"]
        _validate_name(name)
        description = package.get("description", "")
        if any(ord(char) < 32 or ord(char) == 127 for char in description):
            raise PackageError(
                f"Registry search description for '{name}' contains control characters."
            )
        if name.casefold() in seen:
            raise PackageError(f"Registry search index repeats package '{name}'.")
        seen.add(name.casefold())
        if folded_query in f"{name} {description}".casefold():
            results.append({"name": name, "description": description})
    return sorted(results, key=lambda result: result["name"].casefold())


def _origin(url: str) -> tuple[str, str, int | None]:
    parsed = urllib.parse.urlsplit(url)
    return parsed.scheme, (parsed.hostname or "").casefold(), parsed.port


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, origin: tuple[str, str, int | None]) -> None:
        super().__init__()
        self.origin = origin

    def redirect_request(
        self,
        request: urllib.request.Request,
        response: Any,
        code: int,
        message: str,
        headers: Any,
        new_url: str,
    ) -> urllib.request.Request | None:
        target = urllib.parse.urljoin(request.full_url, new_url)
        try:
            parsed = urllib.parse.urlsplit(target)
            target_origin = _origin(target)
        except ValueError as error:
            raise PackageError(f"Registry redirect URL is invalid: {error}") from error
        if (
            target_origin != self.origin
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or (
                parsed.scheme != "https"
                and parsed.hostname not in ("localhost", "127.0.0.1", "::1")
            )
        ):
            raise PackageError(
                "Registry redirects must remain on the configured HTTPS origin."
            )
        return super().redirect_request(
            request, response, code, message, headers, target
        )


def _retry_after_seconds(error: urllib.error.HTTPError) -> float | None:
    value = error.headers.get("Retry-After") if error.headers is not None else None
    if not value:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    if seconds < 0 or seconds > 30:
        return None
    return seconds


def _is_timeout(error: BaseException) -> bool:
    if isinstance(error, TimeoutError):
        return True
    reason = getattr(error, "reason", None)
    if isinstance(reason, TimeoutError):
        return True
    return "timed out" in str(error).casefold()


def _read_response(
    url: str,
    headers: dict[str, str],
    limit: int,
    progress: Callable[[int, int | None], None] | None = None,
) -> tuple[bytes, Any]:
    timeout = http_timeout()
    retries = http_retries()
    backoff = http_backoff()
    attempt = 0
    while True:
        request = urllib.request.Request(url, headers=headers)
        try:
            opener = urllib.request.build_opener(_SafeRedirectHandler(_origin(url)))
            with opener.open(request, timeout=timeout) as response:
                total_header = response.headers.get("Content-Length")
                total: int | None = None
                if total_header is not None:
                    try:
                        total = int(total_header)
                    except ValueError:
                        total = None
                    if total is not None and total > limit:
                        raise PackageError(
                            f"Registry response exceeded the {limit}-byte limit."
                        )
                data = bytearray()
                while True:
                    chunk = response.read(64 * 1024)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > limit:
                        raise PackageError(
                            f"Registry response exceeded the {limit}-byte limit."
                        )
                    if progress is not None:
                        progress(len(data), total)
                if total is not None and len(data) != total:
                    raise http.client.IncompleteRead(bytes(data), total - len(data))
                return bytes(data), response.headers
        except PackageError:
            raise
        except urllib.error.HTTPError as error:
            code = error.code
            if code == 304:
                response_headers = error.headers
                error.close()
                return b"", response_headers
            retry_after = _retry_after_seconds(error)
            detail = error.reason or str(error)
            if code in RETRYABLE_HTTP_CODES and attempt < retries:
                delay = retry_after if retry_after is not None else backoff * (2**attempt)
                if delay > 0:
                    time.sleep(delay)
                attempt += 1
                error.close()
                continue
            if code in (401, 403):
                message = (
                    f"Registry request was rejected (HTTP {code}) for {url}; "
                    "authentication is not supported by this client."
                )
            else:
                message = f"Registry request failed (HTTP {code}) for {url}: {detail}"
            error.close()
            raise PackageError(message) from error
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as error:
            if attempt < retries:
                delay = backoff * (2**attempt)
                if delay > 0:
                    time.sleep(delay)
                attempt += 1
                continue
            if _is_timeout(error):
                raise PackageError(
                    f"Registry request timed out after {timeout:g}s for {url}: {error}"
                ) from error
            raise PackageError(f"Registry request failed for {url}: {error}") from error


def _metadata_path(root: Path, name: str) -> Path:
    return root / ".yuba" / "registry" / f"{name}.json"


def fetch_metadata(
    root: Path,
    name: str,
    endpoint: str,
    offline: bool = False,
    use_cache: bool = True,
    mirrors: Sequence[str] = (),
) -> dict[str, Any]:
    endpoints = _candidate_endpoints(endpoint, mirrors)
    primary = endpoints[0]
    if not use_cache:
        if offline:
            raise PackageError("Uncached metadata requests cannot run offline.")
        last_error: PackageError | None = None
        for candidate in endpoints:
            metadata_url = (
                f"{candidate}/v1/packages/{urllib.parse.quote(name, safe='')}.json"
            )
            try:
                data, _ = _read_response(
                    metadata_url, {"Accept": "application/json"}, MAX_METADATA_BYTES
                )
            except PackageError as error:
                last_error = error
                continue
            return _parse_metadata(data, name)
        assert last_error is not None
        raise last_error

    path = _metadata_path(root, name)
    headers: dict[str, str] = {"Accept": "application/json"}
    cache_headers_path = path.with_suffix(".headers.json")
    try:
        cached = path.read_bytes()
    except FileNotFoundError:
        cached = b""
    except OSError as error:
        raise PackageError(f"Registry metadata cache is unreadable for '{name}': {error}") from error
    try:
        cached_headers = json.loads(cache_headers_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        cached_headers = {}
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise PackageError(f"Registry metadata cache is unreadable for '{name}': {error}") from error
    if not isinstance(cached_headers, dict):
        raise PackageError(f"Registry metadata cache headers are invalid for '{name}'.")
    cached_endpoint = cached_headers.get("endpoint")
    if cached_endpoint not in (None, primary):
        cached = b""
        cached_headers = {}

    if offline:
        if not cached:
            raise PackageError(
                f"Package '{name}' metadata is not cached for offline resolution."
            )
        return _parse_metadata(cached, name)

    for key, header in (("etag", "If-None-Match"), ("last_modified", "If-Modified-Since")):
        value = cached_headers.get(key)
        if value is not None and (
            not isinstance(value, str)
            or len(value) > 8192
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise PackageError(f"Registry metadata cache has an invalid {key} value.")
        if value is not None and cached:
            headers[header] = value
    errors: list[PackageError] = []
    response_headers: Any = None
    data = b""
    for candidate in endpoints:
        metadata_url = (
            f"{candidate}/v1/packages/{urllib.parse.quote(name, safe='')}.json"
        )
        try:
            data, response_headers = _read_response(
                metadata_url, headers, MAX_METADATA_BYTES
            )
        except PackageError as error:
            errors.append(error)
            continue
        break
    else:
        if cached:
            detail = errors[-1] if errors else "unknown error"
            raise PackageError(
                f"Cannot refresh metadata for '{name}' and cached metadata is "
                f"available; retry with --offline to use it. {detail}"
            )
        if len(errors) == 1:
            raise errors[0]
        detail = "; ".join(str(error) for error in errors)
        raise PackageError(f"Cannot fetch metadata for '{name}': {detail}")
    if not data:
        if not cached:
            raise PackageError(
                f"Registry returned not-modified for '{name}' without a cached copy."
            )
        return _parse_metadata(cached, name)

    parsed = _parse_metadata(data, name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, data)
        _atomic_write(
            cache_headers_path,
            json.dumps(
                {
                    "endpoint": primary,
                    "etag": response_headers.get("ETag"),
                    "last_modified": response_headers.get("Last-Modified"),
                },
                sort_keys=True,
            ).encode("utf-8"),
        )
    except OSError as error:
        raise PackageError(f"Cannot cache registry metadata for '{name}': {error}") from error
    return parsed


def prefetch_metadata(
    root: Path,
    names: Sequence[str],
    endpoint: str,
    offline: bool = False,
    mirrors: Sequence[str] = (),
) -> dict[str, dict[str, Any] | PackageError]:
    """Fetch independent metadata documents concurrently within the limit."""
    unique = sorted(set(names))
    if not unique:
        return {}
    endpoints = _candidate_endpoints(endpoint, mirrors)
    if offline or len(unique) == 1 or concurrency_limit() == 1:
        results: dict[str, dict[str, Any] | PackageError] = {}
        for name in unique:
            try:
                results[name] = fetch_metadata(
                    root, name, endpoints[0], offline, mirrors=endpoints[1:]
                )
            except PackageError as error:
                results[name] = error
        return results
    results = {}
    with ThreadPoolExecutor(max_workers=min(concurrency_limit(), len(unique))) as pool:
        futures = {
            name: pool.submit(
                fetch_metadata, root, name, endpoints[0], offline, True, endpoints[1:]
            )
            for name in unique
        }
        for name in unique:
            try:
                results[name] = futures[name].result()
            except PackageError as error:
                results[name] = error
    return results


def _parse_metadata(data: bytes, expected_name: str) -> dict[str, Any]:
    try:
        metadata = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise PackageError(f"Registry metadata for '{expected_name}' is invalid: {error}") from error
    if (
        not isinstance(metadata, dict)
        or isinstance(metadata.get("schema_version"), bool)
        or metadata.get("schema_version") != 1
        or metadata.get("name") != expected_name
        or not isinstance(metadata.get("versions"), dict)
    ):
        raise PackageError(
            f"Registry metadata for '{expected_name}' has an unsupported schema."
        )
    for version, release in metadata["versions"].items():
        try:
            Version.parse(version)
        except ValueError as error:
            raise PackageError(
                f"Registry release '{expected_name}@{version}' has an invalid version: {error}"
            ) from error
        if not isinstance(release, dict):
            raise PackageError(f"Registry release '{expected_name}@{version}' is malformed.")
        if "yanked" in release and not isinstance(release["yanked"], bool):
            raise PackageError(
                f"Registry release '{expected_name}@{version}' has invalid yanked metadata."
            )
        compatible = release.get("yubalang")
        if (
            not isinstance(compatible, list)
            or not compatible
            or any(not isinstance(item, str) for item in compatible)
            or not set(compatible).issubset(SUPPORTED_YUBALANG)
        ):
            raise PackageError(
                f"Registry release '{expected_name}@{version}' has invalid "
                "YubaLANG compatibility metadata."
            )
        artifact = release.get("artifact")
        digest = release.get("sha256")
        if (
            not isinstance(artifact, str)
            or not artifact
            or any(ord(char) < 32 or ord(char) == 127 for char in artifact)
        ):
            raise PackageError(
                f"Registry release '{expected_name}@{version}' has an invalid artifact URL."
            )
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
        ):
            raise PackageError(f"Registry release '{expected_name}@{version}' has invalid SHA-256.")
    return metadata


def release_for(
    metadata: dict[str, Any],
    version: str,
    runtime_version: str,
) -> dict[str, Any]:
    release = metadata["versions"].get(version)
    if release is None:
        raise PackageError(f"Registry has no release {metadata['name']}@{version}.")
    if runtime_version not in release["yubalang"]:
        raise PackageError(
            f"Package '{metadata['name']}@{version}' does not support "
            f"YubaLANG {runtime_version}."
        )
    return release


def artifact_url(endpoint: str, artifact: str) -> str:
    if not isinstance(artifact, str) or not artifact:
        raise PackageError("Registry artifact URL is invalid.")
    try:
        absolute = urllib.parse.urljoin(endpoint + "/", artifact)
        parsed = urllib.parse.urlsplit(absolute)
        parsed.port
    except ValueError as error:
        raise PackageError(f"Registry artifact URL is invalid: {error}") from error
    if (
        parsed.scheme not in ("https", "http")
        or not parsed.hostname
        or _origin(absolute) != _origin(endpoint)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise PackageError(
            "Registry artifact URL must remain on the configured registry origin "
            "without credentials, query, or fragment."
        )
    if parsed.scheme != "https" and parsed.hostname not in (
        "localhost",
        "127.0.0.1",
        "::1",
    ):
        raise PackageError("Registry artifact downloads must use HTTPS.")
    return absolute


def _atomic_write(path: Path, contents: bytes) -> None:
    temporary_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as output:
            temporary_path = Path(output.name)
            output.write(contents)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as error:
        raise PackageError(f"Cannot read cached artifact '{path}': {error}") from error
    return digest.hexdigest()


def _shared_artifact_path(digest: str) -> Path | None:
    cache = _shared_cache_dir()
    if cache is None:
        return None
    return cache / "artifacts" / f"{digest}.tar.gz"


def _store_shared_artifact(digest: str, data: bytes) -> None:
    path = _shared_artifact_path(digest)
    if path is None:
        return
    try:
        if path.is_file():
            try:
                if _sha256_file(path) == digest:
                    return
            except PackageError:
                pass
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, data)
    except (OSError, PackageError):
        # Sharing is an optimization; a read-only cache must not break installs.
        return


def ensure_artifact(
    root: Path,
    resolved: dict[str, Any],
    offline: bool = False,
    progress: Callable[[str], None] | None = None,
    mirrors: Sequence[str] = (),
) -> Path:
    digest = resolved.get("sha256")
    endpoint = resolved.get("registry")
    artifact = resolved.get("artifact")
    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(char not in "0123456789abcdef" for char in digest)
        or not isinstance(endpoint, str)
        or not isinstance(artifact, str)
    ):
        raise PackageError("Registry lock entry has invalid artifact identity.")
    endpoint = registry_url(endpoint)
    archive_path = root / ".yuba" / "artifacts" / f"{digest}.tar.gz"
    if archive_path.is_file():
        if _sha256_file(archive_path) != digest:
            raise PackageError(
                f"Cached registry artifact has an invalid SHA-256: {archive_path}"
            )
        return archive_path

    shared_path = _shared_artifact_path(digest)
    if shared_path is not None and shared_path.is_file():
        if _sha256_file(shared_path) == digest:
            try:
                _atomic_write(archive_path, shared_path.read_bytes())
            except OSError as error:
                raise PackageError(
                    f"Cannot copy shared registry artifact to '{archive_path}': {error}"
                ) from error
            if progress is not None:
                progress(f"Using shared cached artifact {digest}")
            return archive_path
        if offline:
            raise PackageError(
                f"Shared cached artifact failed SHA-256 verification: {shared_path}"
            )
    if offline:
        raise PackageError(
            f"Registry artifact {digest} is not cached for offline installation."
        )
    endpoints = _candidate_endpoints(endpoint, mirrors)
    errors: list[PackageError] = []
    data: bytes | None = None
    for candidate in endpoints:
        url = artifact_url(candidate, artifact)
        last_progress = [-1]

        def on_bytes(downloaded: int, total: int | None) -> None:
            if progress is None:
                return
            if total:
                percentage = min(100, downloaded * 100 // total)
                if percentage != last_progress[0] and (
                    percentage == 100 or percentage - last_progress[0] >= 25
                ):
                    last_progress[0] = percentage
                    progress(f"Downloading {artifact}: {percentage}%")
            elif downloaded // (10 * 1024 * 1024) != last_progress[0]:
                last_progress[0] = downloaded // (10 * 1024 * 1024)
                progress(f"Downloading {artifact}: {downloaded} bytes")

        if progress is not None:
            progress(f"Downloading {artifact} from {candidate}")
        try:
            candidate_data, _ = _read_response(
                url, {}, MAX_ARTIFACT_BYTES, progress=on_bytes
            )
        except PackageError as error:
            errors.append(error)
            continue
        if hashlib.sha256(candidate_data).hexdigest() != digest:
            errors.append(PackageError(f"Registry artifact SHA-256 mismatch for {url}."))
            continue
        data = candidate_data
        if progress is not None:
            progress(f"Verified SHA-256 for {artifact}")
        break
    if data is None:
        if len(errors) == 1:
            raise errors[0]
        detail = "; ".join(str(error) for error in errors)
        raise PackageError(f"Registry artifact download failed for {digest}: {detail}")
    try:
        _atomic_write(archive_path, data)
    except OSError as error:
        raise PackageError(f"Cannot cache registry artifact '{artifact}': {error}") from error
    _store_shared_artifact(digest, data)
    return archive_path


def tree_sha256(root: Path) -> str:
    digest = hashlib.sha256()
    files = []
    for path in root.rglob("*"):
        relative_path = path.relative_to(root)
        if ".yuba" in relative_path.parts or ".git" in relative_path.parts:
            continue
        if path.is_symlink():
            raise PackageError(f"Package contains an unsupported symbolic link: {path}")
        if path.is_file() and path.name != "yuba.lock.json":
            files.append(path)
        elif not path.is_dir() and not path.is_file():
            raise PackageError(f"Package contains an unsupported file type: {path}")
    files.sort(
        key=lambda path: path.relative_to(root).as_posix().encode("utf-8")
    )
    for path in files:
        relative = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        try:
            with path.open("rb") as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError as error:
            raise PackageError(f"Cannot read package file '{path}': {error}") from error
    return digest.hexdigest()


def _recover_package_directory(parent: Path, name: str) -> Path:
    destination = parent / name
    try:
        entries = list(parent.iterdir()) if parent.is_dir() else []
    except OSError as error:
        raise PackageError(f"Cannot inspect package cache '{parent}': {error}") from error
    backups: list[Path] = []
    for entry in entries:
        if entry.name.startswith(f".{name}.install."):
            try:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
            except OSError:
                pass
        elif entry.name.startswith(f".{name}.previous."):
            backups.append(entry)
    if not destination.exists() and backups:
        backups.sort(key=lambda path: path.name)
        restore = backups.pop(0)
        try:
            os.replace(restore, destination)
        except OSError as error:
            raise PackageError(
                f"Cannot restore interrupted package installation '{destination}': {error}"
            ) from error
    for backup in backups:
        if destination.exists():
            try:
                if backup.is_dir() and not backup.is_symlink():
                    shutil.rmtree(backup)
                else:
                    backup.unlink()
            except OSError:
                pass
    return destination


def install_archive(
    root: Path,
    name: str,
    version: str,
    resolved: dict[str, Any],
    offline: bool = False,
    progress: Callable[[str], None] | None = None,
    mirrors: Sequence[str] = (),
) -> Path:
    archive = ensure_artifact(root, resolved, offline, progress, mirrors)
    destination = _recover_package_directory(root / ".yuba" / "packages", name)
    if destination.is_symlink() or (
        destination.exists() and not destination.is_dir()
    ):
        raise PackageError(
            f"Package cache destination is not a regular directory: {destination}"
        )
    expected_tree = resolved.get("tree_sha256")
    if (
        isinstance(expected_tree, str)
        and destination.is_dir()
        and not destination.is_symlink()
    ):
        try:
            if tree_sha256(destination) == expected_tree:
                manifest = read_manifest(destination)
                if manifest["name"] == name and manifest["version"] == version:
                    return destination
        except PackageError:
            pass
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary_context = tempfile.TemporaryDirectory(
            prefix=f".{name}.install.", dir=destination.parent
        )
    except OSError as error:
        raise PackageError(f"Cannot create package install directory '{destination}': {error}") from error
    with temporary_context as temporary:
        temporary_root = Path(temporary)
        _extract_archive(archive, temporary_root)
        manifest = read_manifest(temporary_root)
        if manifest["name"] != name or manifest["version"] != version:
            raise PackageError(
                f"Registry artifact identity mismatch: expected '{name}@{version}', "
                f"found '{manifest['name']}@{manifest['version']}'."
            )
        resolve_entry(temporary_root, manifest)
        if manifest["yubalang"] not in SUPPORTED_YUBALANG:
            raise PackageError(
                f"Package '{name}@{version}' requires unsupported YubaLANG "
                f"{manifest['yubalang']}."
            )
        actual_tree = tree_sha256(temporary_root)
        if expected_tree is not None and expected_tree != actual_tree:
            raise PackageError(
                f"Installed package '{name}@{version}' differs from its lockfile."
            )
        if destination.exists():
            try:
                backup = Path(
                    tempfile.mkdtemp(
                        prefix=f".{name}.previous.", dir=destination.parent
                    )
                )
                backup.rmdir()
            except OSError as error:
                raise PackageError(
                    f"Cannot prepare a safe reinstall for '{name}@{version}': {error}"
                ) from error
            moved_previous = False
            try:
                os.replace(destination, backup)
                moved_previous = True
                os.replace(temporary_root, destination)
            except OSError as install_error:
                if moved_previous:
                    try:
                        os.replace(backup, destination)
                    except OSError as restore_error:
                        raise PackageError(
                            f"Cannot install '{name}@{version}': {install_error}; "
                            f"cannot restore the previous package: {restore_error}"
                        ) from restore_error
                else:
                    try:
                        backup.rmdir()
                    except OSError as cleanup_error:
                        raise PackageError(
                            f"Cannot install '{name}@{version}': {install_error}; "
                            f"cannot remove temporary backup directory '{backup}': "
                            f"{cleanup_error}"
                        ) from cleanup_error
                raise PackageError(
                    f"Cannot install '{name}@{version}': {install_error}"
                ) from install_error
            try:
                shutil.rmtree(backup)
            except OSError as error:
                raise PackageError(
                    f"Installed '{name}@{version}', but could not remove the "
                    f"previous package backup '{backup}': {error}"
                ) from error
        else:
            try:
                os.replace(temporary_root, destination)
            except OSError as error:
                raise PackageError(
                    f"Cannot install '{name}@{version}' at '{destination}': {error}"
                ) from error
    return destination


def verify_cached_installation(
    root: Path,
    name: str,
    resolved: dict[str, Any],
) -> Path:
    endpoint = resolved.get("registry")
    digest = resolved.get("sha256")
    artifact = resolved.get("artifact")
    version = resolved.get("version")
    if (
        not isinstance(endpoint, str)
        or not isinstance(digest, str)
        or len(digest) != 64
        or any(char not in "0123456789abcdef" for char in digest)
        or not isinstance(artifact, str)
        or not isinstance(version, str)
    ):
        raise PackageError(f"Registry lock entry for '{name}' has invalid identity.")
    registry_url(endpoint)
    artifact_url(endpoint, artifact)
    archive = root / ".yuba" / "artifacts" / f"{digest}.tar.gz"
    if not archive.is_file():
        raise PackageError(
            f"Registry artifact for '{name}' is not cached; run "
            "'yubapkg package install'."
        )
    if _sha256_file(archive) != digest:
        raise PackageError(
            f"Cached registry artifact for '{name}' failed SHA-256 verification."
        )
    package_root = root / ".yuba" / "packages" / name
    if not package_root.is_dir():
        raise PackageError(
            f"Registry package '{name}' is not installed; run "
            "'yubapkg package install'."
        )
    expected_tree = resolved.get("tree_sha256")
    if not isinstance(expected_tree, str) or tree_sha256(package_root) != expected_tree:
        raise PackageError(
            f"Installed registry package '{name}' was modified; run "
            "'yubapkg package install'."
        )
    manifest = read_manifest(package_root)
    if manifest["version"] != resolved.get("version"):
        raise PackageError(f"Installed registry package '{name}' has the wrong version.")
    resolve_entry(package_root, manifest)
    return package_root


def _extract_archive(archive: Path, destination: Path) -> None:
    seen: set[str] = set()
    total_size = 0
    try:
        with tarfile.open(archive, mode="r:gz") as source:
            members = source.getmembers()
            if len(members) > MAX_ARCHIVE_FILES:
                raise PackageError(
                    f"Registry artifact contains more than {MAX_ARCHIVE_FILES} entries."
                )
            for member in members:
                name = member.name
                path = PurePosixPath(name)
                try:
                    name.encode("utf-8")
                except UnicodeEncodeError as error:
                    raise PackageError(
                        f"Registry artifact contains an invalid path: {name!r}."
                    ) from error
                portable_name = unicodedata.normalize("NFC", str(path)).casefold()
                if (
                    not name
                    or "\\" in name
                    or any(ord(char) < 32 or ord(char) == 127 for char in name)
                    or str(path) != name.rstrip("/")
                    or path.is_absolute()
                    or any(part in ("", ".", "..") for part in path.parts)
                    or any(
                        ":" in part
                        or part.rstrip(" .") != part
                        or part.split(".", 1)[0].casefold() in _WINDOWS_RESERVED_NAMES
                        or part.casefold() in (".yuba", ".git")
                        for part in path.parts
                    )
                    or portable_name in seen
                    or not (member.isfile() or member.isdir())
                ):
                    raise PackageError(
                        f"Registry artifact contains an unsafe archive entry: {name!r}."
                    )
                seen.add(portable_name)
                total_size += member.size
                if member.size < 0 or total_size > MAX_EXPANDED_BYTES:
                    raise PackageError(
                        f"Registry artifact expands beyond {MAX_EXPANDED_BYTES} bytes."
                    )
            for member in members:
                target = destination.joinpath(*PurePosixPath(member.name).parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = source.extractfile(member)
                if extracted is None:
                    raise PackageError(
                        f"Cannot read archive entry {member.name!r}."
                    )
                with extracted, target.open("xb") as output:
                    shutil.copyfileobj(extracted, output)
    except PackageError:
        raise
    except (OSError, tarfile.TarError, EOFError) as error:
        raise PackageError(f"Cannot extract registry artifact: {error}") from error
