"""TLS verification flags.

The interesting case is a TLS-inspecting corporate proxy (Zscaler and friends):
the chain fails to verify, and the operator needs either the proxy's root CA or
an explicit opt-out. A self-signed fixture server reproduces exactly that.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import typer
from fixture_server import fixture_server

from prefix_drift.cli import _resolve_verify
from prefix_drift.probe import probe_server

FAST = {"interval_ms": 0, "timeout_ms": 5_000, "retry_base_delay": 0.0, "rate_per_sec": 500.0}


@pytest.fixture(scope="module")
def self_signed(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    if not shutil.which("openssl"):
        pytest.skip("openssl not available")
    directory = tmp_path_factory.mktemp("tls")
    cert = directory / "cert.pem"
    key = directory / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert),
            "-days", "1", "-subj", "/CN=127.0.0.1",
            "-addext", "subjectAltName=IP:127.0.0.1",
            "-addext", "basicConstraints=critical,CA:TRUE",
        ],
        check=True,
        capture_output=True,
    )
    combined = directory / "server.pem"
    combined.write_text(cert.read_text() + key.read_text())
    return {"cert": cert, "key": key, "combined": combined}


def test_untrusted_chain_is_reported_with_a_hint(self_signed: dict[str, Path]) -> None:
    with fixture_server("stable", certfile=str(self_signed["combined"])) as url:
        result = probe_server(url, samples=2, connections=1, **FAST)

    assert result.status == "unreachable"
    assert "TLS certificate verification failed" in (result.error or "")
    assert "--ca-bundle" in result.error and "--insecure" in result.error


def test_certificate_failure_is_not_retried(self_signed: dict[str, Path]) -> None:
    """Retrying an untrusted chain cannot help; it must cost one request."""
    with fixture_server("stable", certfile=str(self_signed["combined"])) as url:
        result = probe_server(url, samples=2, connections=1, **FAST)

    assert result.requests_made == 1


def test_insecure_probes_successfully(self_signed: dict[str, Path]) -> None:
    with fixture_server("stable", certfile=str(self_signed["combined"])) as url:
        result = probe_server(url, samples=2, connections=1, verify=False, **FAST)

    assert result.status == "ok"
    assert result.samples and all(s.error is None for s in result.samples)


def test_ca_bundle_probes_successfully(self_signed: dict[str, Path]) -> None:
    with fixture_server("stable", certfile=str(self_signed["combined"])) as url:
        result = probe_server(
            url, samples=2, connections=1, verify=str(self_signed["cert"]), **FAST
        )

    assert result.status == "ok"
    assert result.samples and all(s.error is None for s in result.samples)


def test_resolve_verify_defaults_to_system_trust(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    assert _resolve_verify(False, None) is True


def test_resolve_verify_honours_ssl_cert_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bundle = tmp_path / "ca.pem"
    bundle.write_text("")
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    assert _resolve_verify(False, None) == str(bundle)


def test_resolve_verify_ignores_nonexistent_env_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/nope/ca.pem")
    assert _resolve_verify(False, None) is True


def test_resolve_verify_rejects_both_flags(tmp_path: Path) -> None:
    bundle = tmp_path / "ca.pem"
    bundle.write_text("")
    with pytest.raises(typer.BadParameter):
        _resolve_verify(True, bundle)


def test_resolve_verify_rejects_missing_bundle(tmp_path: Path) -> None:
    with pytest.raises(typer.BadParameter):
        _resolve_verify(False, tmp_path / "nope.pem")
