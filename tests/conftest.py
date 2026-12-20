from __future__ import annotations

import ipaddress
import sys
from pathlib import Path

import pytest

from bom_intelligence.synthetic import build_fixtures


def pytest_sessionstart(session: pytest.Session) -> None:
    """Block test egress while preserving local loopback integration tests."""

    del session

    def deny_network(event: str, args: tuple[object, ...]) -> None:
        if event not in {
            "socket.connect",
            "socket.getaddrinfo",
            "socket.gethostbyname",
            "socket.gethostbyaddr",
            "socket.getnameinfo",
            "socket.sendto",
        }:
            return
        index = 2 if event == "socket.sendto" else 1 if event == "socket.connect" else 0
        endpoint = args[index] if len(args) > index else None
        host = endpoint[0] if isinstance(endpoint, tuple) and endpoint else endpoint
        if isinstance(host, str):
            try:
                if ipaddress.ip_address(host).is_loopback:
                    return
            except ValueError:
                if host.casefold() == "localhost":
                    return
        raise PermissionError("network egress is disabled in tests")

    sys.addaudithook(deny_network)


@pytest.fixture(scope="session")
def fixture_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("synthetic")
    build_fixtures(root)
    return root
