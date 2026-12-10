from __future__ import annotations

import socket

import pytest

from scanbutler import dns

V4 = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))]
V6 = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fd00::5", 443, 0, 0))]
NONAME = socket.gaierror(socket.EAI_NONAME, "Name does not resolve")


def resolver(monkeypatch, answers):
    """A getaddrinfo that answers per family from `answers` and records each call."""
    calls: list[int] = []

    def fake(host, port, family=0, type=0, proto=0, flags=0):  # noqa: A002
        calls.append(family)
        answer = answers[family]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(dns, "_original", fake)
    return calls


def test_musl_nxdomain_for_aaaa_falls_back_to_ipv4(monkeypatch):
    # AdGuard rewrite: A answers, AAAA says NXDOMAIN, so musl fails AF_UNSPEC.
    calls = resolver(monkeypatch, {socket.AF_UNSPEC: NONAME, socket.AF_INET: V4, socket.AF_INET6: NONAME})
    assert dns.getaddrinfo("paperless.example", 443) == V4
    assert calls == [socket.AF_UNSPEC, socket.AF_INET]


def test_ipv6_only_name_falls_back_to_ipv6(monkeypatch):
    resolver(monkeypatch, {socket.AF_UNSPEC: NONAME, socket.AF_INET: NONAME, socket.AF_INET6: V6})
    assert dns.getaddrinfo("v6.example", 443) == V6


def test_unknown_name_still_fails_with_the_first_error(monkeypatch):
    resolver(monkeypatch, {socket.AF_UNSPEC: NONAME, socket.AF_INET: NONAME, socket.AF_INET6: NONAME})
    with pytest.raises(socket.gaierror) as caught:
        dns.getaddrinfo("nowhere.example", 443)
    assert caught.value is NONAME


def test_working_lookup_and_explicit_family_are_untouched(monkeypatch):
    calls = resolver(monkeypatch, {socket.AF_UNSPEC: V4 + V6, socket.AF_INET: NONAME})
    assert dns.getaddrinfo("both.example", 443) == V4 + V6
    with pytest.raises(socket.gaierror):
        dns.getaddrinfo("both.example", 443, socket.AF_INET)
    assert calls == [socket.AF_UNSPEC, socket.AF_INET]


def test_other_lookup_errors_are_not_retried(monkeypatch):
    again = socket.gaierror(socket.EAI_AGAIN, "Try again")
    calls = resolver(monkeypatch, {socket.AF_UNSPEC: again})
    with pytest.raises(socket.gaierror):
        dns.getaddrinfo("busy.example", 443)
    assert calls == [socket.AF_UNSPEC]


def test_install_routes_the_socket_module(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", socket.getaddrinfo)
    dns.install()
    dns.install()
    assert socket.getaddrinfo is dns.getaddrinfo
