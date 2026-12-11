"""IPv6 literal listeners use the corresponding socket family."""
import errno
import socket
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace

import pytest

from dcp.server.http import DCPHTTPServer, create_http_server


@pytest.mark.parametrize(("host", "family"), [("127.0.0.1", socket.AF_INET), ("localhost", socket.AF_INET),
                                              ("::1", socket.AF_INET6), ("[::1]", socket.AF_INET6)])
def test_listener_selects_family_before_socket_creation(host, family, monkeypatch):
    observed = []
    monkeypatch.setattr("socketserver.TCPServer.__init__",
                        lambda server, *args, **kwargs: observed.append(server.address_family))
    DCPHTTPServer((host, 0), BaseHTTPRequestHandler)
    assert observed == [family]


def test_ipv6_loopback_listener():
    try:
        probe = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        with probe:
            probe.bind(("::1", 0))
    except OSError as exc:
        if exc.errno in {errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT}:
            pytest.skip(f"kernel lacks IPv6 loopback: {exc}")
        raise
    app = SimpleNamespace(lifecycle=None, metrics=None)
    with create_http_server(app, host="::1", port=0) as server:
        assert server.socket.family == socket.AF_INET6
        assert server.server_address[:2] == ("::1", server.server_port)
        assert server.server_port > 0
