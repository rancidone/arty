"""On-demand, loopback-only UI hosted by the existing MCP process."""
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
import secrets
import sqlite3
from threading import Lock, Thread
from urllib.parse import urlsplit

from .composition import Conflict


STATIC = {
    "": ("index.html", "text/html; charset=utf-8"),
    "editor.js": ("editor.js", "text/javascript; charset=utf-8"),
    "editor.css": ("editor.css", "text/css; charset=utf-8"),
}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
       "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
MAX_EDIT_BYTES = 4 * 1024 * 1024


class EditorService:
    def __init__(self, store):
        self.store = store
        self.lock = Lock()
        self.server = None
        self.sessions = {}

    def open(self, session_id):
        with self.lock:
            if self.server is None:
                handler = partial(EditorHandler, self)
                self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
                Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05},
                       name="arty-composition", daemon=True).start()
            token = self.sessions.setdefault(session_id, secrets.token_urlsafe(24))
            return f"http://127.0.0.1:{self.server.server_port}/edit/{token}/"

    def route(self, server, token, resource, payload=None):
        with self.lock:
            session_id = next((sid for sid, key in self.sessions.items() if key == token), None)
            if server is not self.server or session_id is None:
                raise FileNotFoundError("Editor session closed. Reopen it through Arty.")
            if payload is not None:
                if resource == "edit":
                    return self.store.edit(session_id, payload)
                if resource in {"close", "stop"}:
                    return self.close_locked(session_id if resource == "close" else None)
                raise FileNotFoundError("Unknown editor action")
        if resource in STATIC:
            filename, content_type = STATIC[resource]
            return content_type, files("art_pipeline").joinpath("composition_ui", filename).read_bytes()
        if resource == "state":
            return "application/json", json.dumps(self.store.status(session_id)).encode()
        parts = resource.split("/")
        if ((len(parts) == 2 and parts[0] == "scene")
                or (len(parts) == 3 and parts[0] in {"mask", "sprite"})):
            return self.store.asset(session_id, *parts)
        raise FileNotFoundError("Unknown editor resource")

    def close(self, session_id=None):
        with self.lock:
            return self.close_locked(session_id)

    def is_open(self, session_id):
        with self.lock:
            return session_id in self.sessions

    def close_locked(self, session_id):
        if session_id is None:
            closed = list(self.sessions)
        else:
            closed = [session_id] if session_id in self.sessions else []
        for key in closed:
            del self.sessions[key]
        if not self.sessions and self.server is not None:
            server = self.server
            self.server = None
            server.shutdown()
            server.server_close()
        return {"closed_sessions": closed, "service_running": self.server is not None}


class EditorHandler(BaseHTTPRequestHandler):
    def __init__(self, service, *args, **kwargs):
        self.service = service
        super().__init__(*args, **kwargs)

    def log_message(self, *args):
        # Keep browser URLs (including session capabilities) out of server logs.
        pass

    def send_content(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, value):
        self.send_content(status, "application/json", json.dumps(value).encode())

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch(post=True)

    def dispatch(self, post=False):
        try:
            host = f"127.0.0.1:{self.server.server_port}"
            if (self.headers.get("Host") != host
                    or self.headers.get("Origin", f"http://{host}") != f"http://{host}"):
                self.send_json(403, {"error": "Editor requests must originate on its loopback address"})
                return
            parts = urlsplit(self.path).path.split("/", 3)
            if len(parts) != 4 or parts[1] != "edit":
                raise FileNotFoundError("Unknown editor address")
            token, resource = parts[2:]
            if post:
                if self.headers.get_content_type() != "application/json":
                    self.send_json(415, {"error": "Expected JSON"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_EDIT_BYTES:
                    self.send_json(413, {"error": "Edit is too large to save in one stroke"})
                    return
                self.connection.settimeout(10)
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("Expected a JSON object")
                self.send_json(200, self.service.route(self.server, token, resource, payload))
            else:
                content_type, body = self.service.route(self.server, token, resource)
                self.send_content(200, content_type, body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Conflict as error:
            self.send_json(409, {"error": str(error)})
        except (FileNotFoundError, StopIteration):
            self.send_json(404, {"error": "Editor session or asset unavailable"})
        except (ValueError, KeyError, TypeError) as error:
            self.send_json(400, {"error": str(error)})
        except (OSError, sqlite3.Error) as error:
            self.send_json(500, {"error": str(error)})
