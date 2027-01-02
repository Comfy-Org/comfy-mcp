"""The optional encoder must stay behind all original media checks."""

import base64
from unittest.mock import Mock

import pytest

from comfy_mcp import server


def test_size_and_kind_before_native(tmp_path, monkeypatch):
    limit = server._NATIVE_MEDIA_MIN_BYTES
    encode = Mock(side_effect=lambda data: base64.b64encode(data).decode())
    monkeypatch.setattr(server, "_native_b64", encode)
    path = tmp_path / "test.png"
    path.write_bytes(b"x" * (limit - 1))
    assert (
        server._read_b64(str(path), limit - 1)
        == base64.b64encode(path.read_bytes()).decode()
    )
    path.write_bytes(b"a" * limit)
    assert server._read_b64(str(path), limit - 1) is None
    assert server._read_b64(str(path), limit + 1) is None
    assert server._read_b64(str(tmp_path / "missing"), limit) is None
    encode.assert_not_called()
    monkeypatch.setattr(server, "_INLINE_IMAGE_MAX_BYTES", limit)
    media = [(str(path), kind) for kind in ("video", "image", "audio")]
    blocks, records = server._render_output_media(media)
    assert [record["inline"] for record in records] == [False, True, False]
    assert [base64.b64decode(block.data, validate=True) for block in blocks] == [
        path.read_bytes()
    ]
    encode.assert_called_once_with(path.read_bytes())


def test_disabled_encoder(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_native_b64", None)
    path = tmp_path / "test.wav"
    data = bytes(range(256)) * 64
    path.write_bytes(data)
    assert server._read_b64(str(path), len(data)) == base64.b64encode(data).decode()


def test_native_matches_standard_library(tmp_path):
    if server._native_b64 is None:
        pytest.skip("optional Rust wheel disabled")
    path = tmp_path / "test.png"
    payload = bytes(range(256)) * 1024
    for size in (4096, 4097, 4098, 65535, 65536, 65537, len(payload)):
        data = payload[:size]
        path.write_bytes(data)
        assert server._read_b64(str(path), size) == base64.b64encode(data).decode()
