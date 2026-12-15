"""Regression checks for the security fixes. Run: python scripts/security_selftest.py"""
from __future__ import annotations

import os
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from servicesystem.services.cms_html import render_cms_markdown
from servicesystem.services.net_guard import _is_blocked_ip, fetch_public_http, resolve_public_ip
from servicesystem.services.rate_limit import clear, hit, too_many
from servicesystem.services.storage import LocalStorageBackend


def check(cond: bool, msg: str) -> None:
    if not cond:
        raise SystemExit(f"FAIL: {msg}")


def test_storage_confinement() -> None:
    base = tempfile.mkdtemp()
    with open(os.path.join(base, "ok.txt"), "w", encoding="utf-8") as fh:
        fh.write("ok")
    store = LocalStorageBackend(base)
    check(store.exists("ok.txt"), "own file must exist")
    check(store.read_path("ok.txt").startswith(os.path.realpath(base)), "path stays inside root")
    check(not store.exists("../etc/passwd"), "parent traversal must not exist")
    check(not store.exists("/etc/passwd"), "absolute path must not exist")
    for bad in ("../etc/passwd", "..\\etc\\passwd", "/etc/passwd", "tickets/../../etc/passwd"):
        try:
            store.read_path(bad)
        except ValueError:
            continue
        raise SystemExit(f"FAIL: traversal accepted: {bad}")


def test_ssrf_guard() -> None:
    for ip in ("127.0.0.1", "10.1.2.3", "192.168.1.4", "169.254.169.254", "::1", "fd00::1"):
        check(_is_blocked_ip(ip), ip)
    check(not _is_blocked_ip("1.1.1.1"), "public ip")
    for url in ("file:///etc/passwd", "http://127.0.0.1/", "http://169.254.169.254/latest", "http://10.0.0.5/", "gopher://1.1.1.1/"):
        try:
            fetch_public_http(url)
        except ValueError:
            continue
        raise SystemExit(f"FAIL: url allowed: {url}")
    try:
        resolve_public_ip("localhost", 80)
    except ValueError:
        pass
    else:
        raise SystemExit("FAIL: localhost resolved")


def test_markdown_xss() -> None:
    samples = [
        "<script>alert(1)</script>",
        "[x](javascript:alert(1))",
        '<img src=x onerror=alert(1)>',
        '<a href="javascript:alert(1)">x</a>',
    ]
    for src in samples:
        html = render_cms_markdown(src).lower()
        check("<script" not in html, src)
        check("javascript:" not in html, src)
        check("onerror" not in html, src)


def test_rate_limit() -> None:
    clear("t")
    check(not too_many("t", limit=2, window_sec=60), "empty")
    hit("t")
    check(not too_many("t", limit=2, window_sec=60), "one")
    hit("t")
    check(too_many("t", limit=2, window_sec=60), "two")
    clear("t")


if __name__ == "__main__":
    test_storage_confinement()
    test_ssrf_guard()
    test_markdown_xss()
    test_rate_limit()
    print("security selftest ok")
