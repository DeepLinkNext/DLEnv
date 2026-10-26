"""Read-only OCI registry fixture: real layer bytes, real Docker pull, no upload API.

Used for offline service acceptance. It is not a Hub or production Registry.
"""
import argparse
import hashlib
import json
import shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def serve(layer, diff_id, receipt):
    layer = Path(layer)
    def digest(data):
        return "sha256:" + hashlib.sha256(data).hexdigest()
    layer_hash = hashlib.file_digest(layer.open("rb"), "sha256").hexdigest()
    config = json.dumps({"architecture": "amd64", "os": "linux",
        "config": {"Env": ["PATH=/usr/local/bin:/usr/bin:/bin:/opt/uenv/runtime/bin"],
                   "Cmd": ["/bin/sh"]},
        "rootfs": {"type": "layers", "diff_ids": [diff_id]}}, separators=(",", ":")).encode()
    media = "application/vnd.docker.distribution.manifest.v2+json"
    manifest = json.dumps({"schemaVersion": 2, "mediaType": media,
        "config": {"mediaType": "application/vnd.docker.container.image.v1+json",
                   "size": len(config), "digest": digest(config)},
        "layers": [{"mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip",
                    "size": layer.stat().st_size, "digest": "sha256:" + layer_hash}]},
        separators=(",", ":")).encode()
    counts = {"layer_reads": 0}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_HEAD(self):
            self.respond(False)
        def do_GET(self):
            self.respond(True)
        def respond(self, body):
            tail = self.path.split("?")[0]
            data, path, content_type = b"{}", None, "application/json"
            if tail == "/v2/":
                pass
            elif tail == "/stats":
                data = json.dumps(counts).encode()
            elif tail.startswith("/v2/") and tail.rsplit("/", 1)[-1] in {"latest", digest(manifest)} and "/manifests/" in tail:
                data, content_type = manifest, media
            elif tail.startswith("/v2/") and tail.endswith("/blobs/" + digest(config)):
                data = config
            elif tail.startswith("/v2/") and tail.endswith("/blobs/sha256:" + layer_hash):
                path, content_type = layer, "application/octet-stream"
                if body:
                    counts["layer_reads"] += 1
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(path.stat().st_size if path else len(data)))
            self.send_header("Docker-Distribution-Api-Version", "registry/2.0")
            if content_type == media:
                self.send_header("Docker-Content-Digest", digest(manifest))
            self.end_headers()
            if body:
                if path:
                    with path.open("rb") as stream:
                        shutil.copyfileobj(stream, self.wfile)
                else:
                    self.wfile.write(data)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    origin = f"127.0.0.1:{server.server_port}"
    Path(receipt).write_text(json.dumps({"image": origin + "/fixture@" + digest(manifest),
        "stats": "http://" + origin + "/stats", "layer_bytes": layer.stat().st_size}))
    server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--layer", required=True)
    parser.add_argument("--diff-id", required=True)
    parser.add_argument("--receipt", required=True)
    args = parser.parse_args()
    serve(args.layer, args.diff_id, args.receipt)
