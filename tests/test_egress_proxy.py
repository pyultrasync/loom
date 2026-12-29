"""Hermetic tests for loom.egress_proxy — the agent sandbox allow-list egress proxy
(SIMULATION S1-4 sandboxed agent spawn, E14 environment-class doctor remedy).

Loopback ephemeral ports and socketpair fakes only: no DNS, no real upstream, every
socket operation bounded by a timeout, every server shut down in finally.
"""
from __future__ import annotations

import contextlib
import importlib.util
import shlex
import socket
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from loom.catalogd.schema import load_catalog
from loom.config import Config
from loom.egress_proxy import ALLOWED_HOSTS, egress_proxy_line, is_allowed, main, make_server

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]

_LISTED = ["api.anthropic.com", "platform.claude.com", "claude.ai", "pypi.org",
           "files.pythonhosted.org", "registry.npmjs.org"]


class FakeUpstream:
    """SIMULATION S1-4: the one upstream-connector fake; records (host, port), returns
    one end of a socketpair and keeps the peer for the test to read."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []
        self.peers: list[socket.socket] = []
        self.called = threading.Event()

    def __call__(self, host: str, port: int) -> socket.socket:
        self.calls.append((host, port))
        a, b = socket.socketpair()
        b.settimeout(5)
        self.peers.append(b)
        self.called.set()
        return a

    def close(self) -> None:
        for p in self.peers:
            p.close()


@contextlib.contextmanager
def _serve(connect):
    srv = make_server("127.0.0.1", 0, connect=connect)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


def _client(port: int) -> socket.socket:
    return socket.create_connection(("127.0.0.1", port), timeout=5)


def _status(sock: socket.socket) -> str:
    buf = b""
    while b"\r\n" not in buf:
        chunk = sock.recv(1024)
        if not chunk:
            break
        buf += chunk
    return buf.split(b"\r\n", 1)[0].decode("latin-1")


def _recv_until(sock: socket.socket, marker: bytes) -> bytes:
    buf = b""
    while marker not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf


@pytest.fixture
def fake():
    f = FakeUpstream()
    yield f
    f.close()


def test_allowed_hosts_exact():
    """SIMULATION S1-4: the allow list is exactly the six hosts; no code host."""
    assert ALLOWED_HOSTS == set(_LISTED)
    for h in ALLOWED_HOSTS:
        for code_host in ("github", "gitlab", "bitbucket"):
            assert code_host not in h


@pytest.mark.parametrize("host, expected", [
    *[(h, True) for h in _LISTED],
    ("API.Anthropic.COM", True),
    ("pypi.org.", True),
    ("github.com", False),
    ("api.github.com", False),
    ("gitlab.com", False),
    ("bitbucket.org", False),
    ("codeload.github.com", False),
    ("raw.githubusercontent.com", False),
    ("evil.pypi.org", False),
    ("pypi.org.evil.com", False),
    ("1.2.3.4", False),
    ("[::1]", False),
    ("", False),
])
def test_is_allowed(host, expected):
    """SIMULATION S1-4: exact case-insensitive membership; no suffix/subdomain/IP."""
    assert is_allowed(host) is expected


def test_import_has_no_side_effects():
    """SIMULATION S1-4: importing the module starts no thread (and binds nothing)."""
    proc = subprocess.run(
        [sys.executable, "-c",
         "import threading, loom.egress_proxy; assert threading.active_count() == 1"],
        cwd=_ROOT, capture_output=True, text=True, timeout=10, check=False)
    assert proc.returncode == 0, proc.stderr


def test_connect_allowed_tunnels(fake):
    """SIMULATION S1-4: CONNECT to a listed host on 443 tunnels bytes to upstream."""
    with _serve(fake) as port, _client(port) as c:
        c.sendall(b"CONNECT api.anthropic.com:443 HTTP/1.1\r\nHost: api.anthropic.com:443\r\n\r\n")
        assert _status(c).startswith("HTTP/1.1 200")
        c.sendall(b"ping")
        assert fake.peers[0].recv(4) == b"ping"
    assert fake.calls == [("api.anthropic.com", 443)]


def test_connect_code_host_refused(fake):
    """SIMULATION S1-4: CONNECT github.com:443 -> 403; upstream never contacted."""
    with _serve(fake) as port, _client(port) as c:
        c.sendall(b"CONNECT github.com:443 HTTP/1.1\r\nHost: github.com:443\r\n\r\n")
        assert _status(c).startswith("HTTP/1.1 403")
    assert fake.calls == []


def test_connect_non_443_refused(fake):
    """SIMULATION S1-4: CONNECT to a listed host on a non-443 port -> 403."""
    with _serve(fake) as port, _client(port) as c:
        c.sendall(b"CONNECT pypi.org:22 HTTP/1.1\r\nHost: pypi.org:22\r\n\r\n")
        assert _status(c).startswith("HTTP/1.1 403")
    assert fake.calls == []


def test_plain_http_unlisted_refused(fake):
    """SIMULATION S1-4: plain HTTP to an unlisted host -> 403; no upstream."""
    with _serve(fake) as port, _client(port) as c:
        c.sendall(b"GET http://github.com/ HTTP/1.1\r\nHost: github.com\r\n\r\n")
        assert _status(c).startswith("HTTP/1.1 403")
    assert fake.calls == []


def test_plain_http_listed_forwarded(fake):
    """SIMULATION S1-4: plain HTTP to a listed host is rewritten to origin-form and
    forwarded with Connection: close."""
    with _serve(fake) as port, _client(port) as c:
        c.sendall(b"GET http://pypi.org/simple/ HTTP/1.1\r\nHost: pypi.org\r\n"
                  b"Proxy-Connection: keep-alive\r\n\r\n")
        assert fake.called.wait(5)
        got = _recv_until(fake.peers[0], b"\r\n\r\n")
    assert got.startswith(b"GET /simple/ HTTP/1.1\r\n")
    assert b"Connection: close" in got
    assert b"Proxy-Connection" not in got
    assert fake.calls == [("pypi.org", 80)]


def test_python_m_no_args_exits_promptly():
    """SIMULATION S1-4: `python -m loom.egress_proxy` with no args prints usage, never serves."""
    proc = subprocess.run([sys.executable, "-m", "loom.egress_proxy"], cwd=_ROOT,
                          capture_output=True, text=True, timeout=10, check=False)
    assert proc.returncode in (0, 2)
    assert "usage" in proc.stderr.lower()


def test_noarg_harness_passes():
    """SIMULATION S1-4: the CI no-arg main() harness passes for this module."""
    spec = importlib.util.spec_from_file_location(
        "noarg_main_check", _ROOT / "scripts" / "noarg_main_check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.check_module(_ROOT, "loom.egress_proxy", timeout=10) is None


def test_main_no_args_returns_2_in_process():
    """SIMULATION S1-4: main([]) returns 2 without binding."""
    assert main([]) == 2


def test_doctor_ok_against_real_proxy(fake):
    """SIMULATION E14: doctor reads OK when the running proxy refuses github.com."""
    with _serve(fake) as port:
        line = egress_proxy_line(f"http://127.0.0.1:{port}")
    assert line == f"  [OK] agent-sandbox-egress-proxy: refusing github.com (127.0.0.1:{port})"
    assert fake.calls == []


def test_doctor_unreachable():
    """SIMULATION E14: nothing listening -> unreachable WARN."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    line = egress_proxy_line(f"http://127.0.0.1:{port}")
    assert line.startswith("  [WARN] agent-sandbox-egress-proxy: unreachable (127.0.0.1:")


def test_doctor_blank():
    """SIMULATION E14: blank setting -> unset WARN without probing."""
    assert egress_proxy_line("") == (
        "  [WARN] agent-sandbox-egress-proxy: unset (AGENT_SANDBOX_PROXY is blank)")


def test_doctor_unusable_scheme():
    """SIMULATION E14: a non-http proxy URL -> unusable WARN."""
    assert egress_proxy_line("https://127.0.0.1:3128").startswith(
        "  [WARN] agent-sandbox-egress-proxy: unusable")


def test_doctor_not_enforcing():
    """SIMULATION E14: a proxy that tunnels github.com -> not enforcing WARN."""
    peers: list[socket.socket] = []

    def connect(addr, timeout):
        a, b = socket.socketpair()
        b.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        peers.append(b)
        return a

    try:
        line = egress_proxy_line("http://127.0.0.1:3128", connect=connect)
    finally:
        for p in peers:
            p.close()
    assert line == ("  [WARN] agent-sandbox-egress-proxy: not enforcing "
                    "(CONNECT github.com:443 answered 200, expected 403)")


def test_doctor_docker_alias_probes_loopback():
    """SIMULATION E14: host.docker.internal is probed host-side at 127.0.0.1 with 2s."""
    seen: list[tuple] = []

    def rec(addr, timeout):
        seen.append((addr, timeout))
        raise ConnectionRefusedError

    line = egress_proxy_line("http://host.docker.internal:3128", connect=rec)
    assert seen == [(("127.0.0.1", 3128), 2.0)]
    assert "unreachable (127.0.0.1:3128: ConnectionRefusedError)" in line


def test_catalog_entry():
    """SIMULATION E14: the catalog artifact mirrors ALLOWED_HOSTS and the proxy port."""
    res = load_catalog(_ROOT / "catalog.yaml")
    assert res.clean, res.warnings
    entry = res.catalog.artifacts["agent-sandbox-egress-proxy"]
    assert set(entry["allowed_hosts"]) == ALLOWED_HOSTS
    assert entry["module"] == "loom.egress_proxy"
    assert entry["proxy_setting"] == "AGENT_SANDBOX_PROXY"
    toks = shlex.split(entry["command"])
    assert toks[-3:-1] == ["serve", "--listen"]
    listen_port = int(toks[-1].rpartition(":")[2])
    assert listen_port == urlsplit(Config().agent_sandbox_proxy).port
