import hashlib
import io
import json
import threading
import time
import tarfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def package_archive(
    name,
    version,
    dependencies=None,
    *,
    files=None,
    manifest_extra=None,
    yubalang="1.3",
    entry="main.yl",
):
    manifest = {
        "name": name,
        "version": version,
        "entry": entry,
        "yubalang": yubalang,
        "dependencies": dependencies or {},
    }
    if manifest_extra:
        manifest.update(manifest_extra)
    contents = {
        "yuba.json": json.dumps(manifest).encode("utf-8"),
        "main.yl": b'text output "registry package"\n',
    }
    if files:
        contents.update(files)
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for filename, data in contents.items():
            member = tarfile.TarInfo(filename)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return output.getvalue()


class RegistryServer:
    def __init__(self):
        self.artifacts = {}
        self.metadata = {}
        self.search_index = b'{"schema_version":1,"packages":[]}'
        self.metadata_requests = []
        self.artifact_requests = []
        self.request_log = []
        self.fail_paths = {}
        self.always_fail = {}
        self.delays = {}
        self.metadata_delay = 0.0
        self.track_metadata_concurrency = False
        self.active_metadata = 0
        self.max_active_metadata = 0
        self.truncated_artifacts = set()
        self.truncate_once = set()
        self.lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _write(self, body):
                try:
                    self.wfile.write(body)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass

            def _send_status(self, code, body=b"", headers=None):
                self.send_response(code)
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self._write(body)

            def _failed_status(self, path):
                with owner.lock:
                    queue = owner.fail_paths.get(path)
                    if queue:
                        code = queue.pop(0)
                        return code
                    if path in owner.always_fail:
                        return owner.always_fail[path]
                return None

            def do_GET(self):
                path = self.path
                with owner.lock:
                    owner.request_log.append(path)
                failure = self._failed_status(path)
                if failure is not None:
                    self._send_status(failure, headers={"Retry-After": "0"})
                    return
                delay = owner.delays.get(path)
                if delay is None and path.startswith("/v1/packages/"):
                    delay = owner.metadata_delay
                if delay:
                    time.sleep(delay)
                if path == "/redirect":
                    self._send_status(
                        302, headers={"Location": "https://example.invalid/"}
                    )
                    return
                if path == "/v1/search.json":
                    self._send_status(200, owner.search_index)
                    return
                if path.startswith("/v1/packages/"):
                    name = path.rsplit("/", 1)[-1]
                    if name.endswith(".json"):
                        name = name[:-5]
                    with owner.lock:
                        owner.metadata_requests.append(
                            (name, self.headers.get("If-None-Match"))
                        )
                        if owner.track_metadata_concurrency:
                            owner.active_metadata += 1
                            owner.max_active_metadata = max(
                                owner.max_active_metadata, owner.active_metadata
                            )
                    try:
                        if owner.track_metadata_concurrency:
                            time.sleep(owner.metadata_delay or 0.1)
                        with owner.lock:
                            body = owner.metadata.get(name)
                        if body is None:
                            self._send_status(404)
                            return
                        etag = f'"{hashlib.sha256(body).hexdigest()}"'
                        if self.headers.get("If-None-Match") == etag:
                            self._send_status(304, headers={"ETag": etag})
                            return
                        self._send_status(
                            200,
                            body,
                            headers={
                                "Content-Type": "application/json",
                                "ETag": etag,
                                "Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT",
                            },
                        )
                    finally:
                        if owner.track_metadata_concurrency:
                            with owner.lock:
                                owner.active_metadata -= 1
                    return
                filename = path.rsplit("/", 1)[-1]
                with owner.lock:
                    body = owner.artifacts.get(filename)
                    truncated = filename in owner.truncated_artifacts
                    if filename in owner.truncate_once:
                        owner.truncate_once.discard(filename)
                        truncated = True
                    if body is not None:
                        owner.artifact_requests.append(filename)
                if body is None:
                    self._send_status(404)
                    return
                if truncated:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self._write(body[: max(1, len(body) // 2)])
                    self.close_connection = True
                    return
                self._send_status(200, body)

            def log_message(self, _format, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def endpoint(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    def add_package(
        self,
        name,
        version,
        dependencies=None,
        *,
        archive_bytes=None,
        filename=None,
        artifact_present=True,
        metadata_overrides=None,
        files=None,
        manifest_extra=None,
        yubalang="1.3",
    ):
        artifact = (
            archive_bytes
            if archive_bytes is not None
            else package_archive(
                name,
                version,
                dependencies,
                files=files,
                manifest_extra=manifest_extra,
                yubalang=yubalang,
            )
        )
        digest = hashlib.sha256(artifact).hexdigest()
        filename = filename or f"{name}-{version}.tar.gz"
        if artifact_present:
            self.artifacts[filename] = artifact
        with self.lock:
            existing = self.metadata.get(name)
            if existing is not None:
                metadata = json.loads(existing)
            else:
                metadata = {"schema_version": 1, "name": name, "versions": {}}
            release = {
                "yubalang": [yubalang],
                "artifact": f"artifacts/{filename}",
                "sha256": digest,
            }
            if metadata_overrides:
                release.update(metadata_overrides)
            metadata["versions"][version] = release
            self.metadata[name] = json.dumps(metadata).encode("utf-8")
        return digest

    def add_archive(self, name, version, artifact, *, metadata_overrides=None):
        return self.add_package(
            name,
            version,
            archive_bytes=artifact,
            filename=f"{name}-{version}.tar.gz",
            metadata_overrides=metadata_overrides,
        )

    def set_metadata(self, name, metadata):
        self.metadata[name] = json.dumps(metadata).encode("utf-8")

    def clear_requests(self):
        with self.lock:
            self.metadata_requests.clear()
            self.artifact_requests.clear()
            self.request_log.clear()
            self.max_active_metadata = 0

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
