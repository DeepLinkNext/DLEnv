"""Local-only website for real browser interaction and file-transfer tests."""

from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PAGE = b"""<!doctype html><html><body>
<h1>UENV_BROWSER_OK</h1>
<input id="UENV_INPUT" placeholder="UENV_INPUT">
<button id="UENV_SAVE" onclick="document.getElementById('saved').textContent='SAVED:'+document.getElementById('UENV_INPUT').value;fetch('/save',{method:'POST',body:document.getElementById('UENV_INPUT').value})">UENV_SAVE</button>
<input id="UENV_UPLOAD" placeholder="UENV_UPLOAD" type="file" onchange="this.files[0].text().then(t=>fetch('/upload',{method:'POST',body:t})).then(()=>document.getElementById('uploaded').textContent='UPLOAD_OK')">
<a id="UENV_DOWNLOAD" href="/download" download="download.txt">UENV_DOWNLOAD</a>
<p id="saved"></p><p id="uploaded"></p>
</body></html>"""


class Site(BaseHTTPRequestHandler):
    def do_GET(self):
        first = Path("/workspace/initial-cookie.txt")
        if not first.exists():
            first.write_text(self.headers.get("Cookie", ""))
        self.send_response(200)
        self.send_header("Set-Cookie", "UENV_SESSION_SENTINEL=1; Path=/")
        if self.path == "/download":
            body = b"BROWSER_DOWNLOAD_PAYLOAD"
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header(
                "Content-Disposition", 'attachment; filename="download.txt"'
            )
        else:
            body = PAGE
            self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        Path(
            "/workspace/received-save.txt"
            if self.path == "/save"
            else "/workspace/received-upload.txt"
        ).write_bytes(body)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", 8765), Site).serve_forever()
