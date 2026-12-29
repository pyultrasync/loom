"""loom.egress_proxy — stdlib-only allow-list egress proxy for the agent sandbox.

The sandbox container reaches the network only through AGENT_SANDBOX_PROXY; this
module is that proxy. It tunnels CONNECT to port 443 and forwards plain absolute-URI
HTTP to port 80, and only for the exact hosts in ALLOWED_HOSTS (no code host, no
subdomains). Every other request is refused with 403 and a logged warning, and a
refused request never opens an upstream connection. No TLS interception.

Nothing runs at import: serving starts only via ``serve --listen HOST:PORT``.
``egress_proxy_line`` is the read-only doctor probe used by ``loom.liveness doctor``.
"""
from __future__ import annotations

import argparse
import logging
import selectors
import socket
import socketserver
import sys
import urllib.parse
from collections.abc import Callable

ALLOWED_HOSTS: frozenset[str] = frozenset({
    "api.anthropic.com",
    "platform.claude.com",
    "claude.ai",
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
})
CONNECT_PORT = 443
HTTP_PORT = 80
UPSTREAM_CONNECT_TIMEOUT_SEC = 10.0
DOCTOR_PROBE_TIMEOUT_SEC = 2.0
DOCTOR_NAME = "agent-sandbox-egress-proxy"
PROBE_REFUSED_HOST = "github.com"
DOCKER_HOST_ALIAS = "host.docker.internal"

_MAX_HEADER_LINES = 100
_MAX_LINE = 65537
_DROPPED_HEADERS = frozenset({"proxy-connection", "proxy-authorization", "connection"})

_log = logging.getLogger("loom.egress_proxy")

Connector = Callable[[str, int], socket.socket]


def _normalize(host: str) -> str:
    return host.lower().removesuffix(".")


def is_allowed(host: str) -> bool:
    """Exact, case-insensitive membership in ALLOWED_HOSTS (one trailing dot stripped)."""
    return _normalize(host) in ALLOWED_HOSTS


def _default_connect(host: str, port: int) -> socket.socket:
    s = socket.create_connection((host, port), timeout=UPSTREAM_CONNECT_TIMEOUT_SEC)
    s.settimeout(None)
    return s


def _relay(a: socket.socket, b: socket.socket) -> None:
    """Copy bytes both ways until either side closes or errors; close both."""
    sel = selectors.DefaultSelector()
    try:
        sel.register(a, selectors.EVENT_READ, b)
        sel.register(b, selectors.EVENT_READ, a)
        while True:
            for key, _ in sel.select():
                src: socket.socket = key.fileobj  # type: ignore[assignment]
                dst: socket.socket = key.data
                try:
                    data = src.recv(65536)
                    if not data:
                        return
                    dst.sendall(data)
                except OSError:
                    return
    finally:
        sel.close()
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass


class _Handler(socketserver.StreamRequestHandler):
    rbufsize = 0  # unbuffered: no client bytes are lost behind the header read

    server: EgressProxyServer

    def _reply(self, code: int, phrase: str, reason: str, target: str = "") -> None:
        _log.warning("egress_proxy_refused code=%s target=%s reason=%s", code, target, reason)
        try:
            self.wfile.write(
                f"HTTP/1.1 {code} {phrase}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                .encode("latin-1"))
        except OSError:
            pass

    def handle(self) -> None:
        line = self.rfile.readline(_MAX_LINE)
        parts = line.decode("latin-1").split()
        if len(parts) != 3:
            self._reply(400, "Bad Request", "malformed request line")
            return
        method, target, version = parts
        headers: list[str] = []
        while True:
            h = self.rfile.readline(_MAX_LINE)
            if h in (b"\r\n", b"\n", b""):
                break
            headers.append(h.decode("latin-1").rstrip("\r\n"))
            if len(headers) > _MAX_HEADER_LINES:
                self._reply(400, "Bad Request", "too many header lines", target)
                return
        if method == "CONNECT":
            self._connect(target)
        else:
            self._forward(method, target, version, headers)

    def _open(self, host: str, port: int, target: str) -> socket.socket | None:
        try:
            return self.server.connect(_normalize(host), port)
        except OSError as exc:
            self._reply(502, "Bad Gateway", f"upstream connect failed: {type(exc).__name__}",
                        target)
            return None

    def _connect(self, target: str) -> None:
        host, sep, port = target.rpartition(":")
        if not sep or not port.isdigit():
            self._reply(400, "Bad Request", "CONNECT target must be HOST:PORT", target)
            return
        if int(port) != CONNECT_PORT:
            self._reply(403, "Forbidden", "CONNECT port not 443", target)
            return
        if not is_allowed(host):
            self._reply(403, "Forbidden", "host not in allow list", target)
            return
        up = self._open(host, CONNECT_PORT, target)
        if up is None:
            return
        self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        _relay(self.connection, up)

    def _forward(self, method: str, target: str, version: str, headers: list[str]) -> None:
        u = urllib.parse.urlsplit(target)
        if u.scheme != "http" or not u.hostname:
            self._reply(400, "Bad Request", "absolute http URI required", target)
            return
        try:
            port = u.port or HTTP_PORT
        except ValueError:
            self._reply(400, "Bad Request", "invalid port", target)
            return
        if port != HTTP_PORT:
            self._reply(403, "Forbidden", "HTTP port not 80", target)
            return
        if not is_allowed(u.hostname):
            self._reply(403, "Forbidden", "host not in allow list", target)
            return
        up = self._open(u.hostname, HTTP_PORT, target)
        if up is None:
            return
        query = "?" + u.query if u.query else ""
        out = [f"{method} {u.path or '/'}{query} {version}\r\n"]
        for h in headers:
            name = h.split(":", 1)[0].strip().lower()
            if name not in _DROPPED_HEADERS:
                out.append(h + "\r\n")
        out.append("Connection: close\r\n\r\n")
        try:
            up.sendall("".join(out).encode("latin-1"))
        except OSError:
            up.close()
            return
        _relay(self.connection, up)


class EgressProxyServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], *, connect: Connector | None = None) -> None:
        self.connect = connect or _default_connect
        super().__init__(address, _Handler)


def make_server(host: str, port: int, *, connect: Connector | None = None) -> EgressProxyServer:
    """Bind (only when called) and return the proxy server; caller runs serve_forever."""
    return EgressProxyServer((host, port), connect=connect)


def egress_proxy_line(proxy_url: str, *,
                      connect: Callable[..., socket.socket] | None = None,
                      timeout: float = DOCTOR_PROBE_TIMEOUT_SEC) -> str:
    """One doctor line: OK only when the proxy answers CONNECT github.com:443 with 403.
    Never raises; every other outcome is a WARN with a plain reason."""
    name = DOCTOR_NAME
    if not proxy_url.strip():
        return f"  [WARN] {name}: unset (AGENT_SANDBOX_PROXY is blank)"
    unusable = f"  [WARN] {name}: unusable (AGENT_SANDBOX_PROXY must be http://HOST:PORT: {proxy_url})"
    u = urllib.parse.urlsplit(proxy_url)
    if u.scheme != "http" or not u.hostname:
        return unusable
    try:
        port = u.port or 80
    except ValueError:
        return unusable
    probe_host = "127.0.0.1" if u.hostname == DOCKER_HOST_ALIAS else u.hostname
    connect = connect or socket.create_connection
    try:
        sock = connect((probe_host, port), timeout=timeout)
    except OSError as exc:
        return f"  [WARN] {name}: unreachable ({probe_host}:{port}: {type(exc).__name__})"
    buf = b""
    try:
        sock.settimeout(timeout)
        sock.sendall(f"CONNECT {PROBE_REFUSED_HOST}:443 HTTP/1.1\r\n"
                     f"Host: {PROBE_REFUSED_HOST}:443\r\n\r\n".encode("ascii"))
        while b"\r\n" not in buf and len(buf) < 1024:
            chunk = sock.recv(1024 - len(buf))
            if not chunk:
                break
            buf += chunk
    except OSError as exc:
        return f"  [WARN] {name}: unreachable ({probe_host}:{port}: {type(exc).__name__})"
    finally:
        try:
            sock.close()
        except OSError:
            pass
    status_line = buf.split(b"\r\n", 1)[0].decode("latin-1")
    fields = status_line.split()
    code = fields[1] if len(fields) >= 2 else ""
    if code == "403":
        return f"  [OK] {name}: refusing {PROBE_REFUSED_HOST} ({probe_host}:{port})"
    return (f"  [WARN] {name}: not enforcing (CONNECT {PROBE_REFUSED_HOST}:443 answered "
            f"{code or 'nothing'}, expected 403)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="loom.egress_proxy")
    sub = parser.add_subparsers(dest="cmd")
    s = sub.add_parser("serve")
    s.add_argument("--listen", required=True, help="HOST:PORT")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if args.cmd is None:
        parser.print_usage(sys.stderr)
        return 2
    host, sep, port = args.listen.rpartition(":")
    if not sep or not host or not port.isdigit():
        parser.error(f"--listen must be HOST:PORT, got {args.listen!r}")
    server = make_server(host, int(port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
