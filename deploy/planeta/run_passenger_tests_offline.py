#!/usr/bin/env python3
"""Validation-only passenger pytest entry point: allow local test sockets, deny providers."""
import ipaddress
import socket
import sys


def is_local_host(host):
    if host is None or host == b"" or host == "":
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "strict")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except (ValueError, AttributeError):
        return False


def _require_local_address(sock, address):
    if sock.family == getattr(socket, "AF_UNIX", None):
        return
    if not isinstance(address, tuple) or not address or not is_local_host(address[0]):
        raise OSError("Passenger validation external network disabled")


def install_network_guard():
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_sendto = socket.socket.sendto
    orig_getaddrinfo = socket.getaddrinfo
    orig_gethostbyname = socket.gethostbyname
    orig_gethostbyname_ex = socket.gethostbyname_ex

    def connect(sock, address):
        _require_local_address(sock, address)
        return orig_connect(sock, address)

    def connect_ex(sock, address):
        _require_local_address(sock, address)
        return orig_connect_ex(sock, address)

    def sendto(sock, data, *args):
        _require_local_address(sock, args[-1])
        return orig_sendto(sock, data, *args)

    def getaddrinfo(host, *args, **kwargs):
        if not is_local_host(host):
            raise OSError("Passenger validation external DNS disabled")
        return orig_getaddrinfo(host, *args, **kwargs)

    def gethostbyname(host):
        if not is_local_host(host):
            raise OSError("Passenger validation external DNS disabled")
        return orig_gethostbyname(host)

    def gethostbyname_ex(host):
        if not is_local_host(host):
            raise OSError("Passenger validation external DNS disabled")
        return orig_gethostbyname_ex(host)

    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    socket.socket.sendto = sendto
    socket.getaddrinfo = getaddrinfo
    socket.gethostbyname = gethostbyname
    socket.gethostbyname_ex = gethostbyname_ex


if __name__ == "__main__":
    install_network_guard()
    import pytest
    raise SystemExit(pytest.main(sys.argv[1:]))
