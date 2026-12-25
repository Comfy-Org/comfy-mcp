# Optional inline media encoder

The MCP server normally uses Python's standard library. To try the Rust encoder,
install this directory in the same Python environment as the server, then set
`MODELVAULT_NATIVE=1` for that server process before startup. Omit the variable
to turn it off. No change to comfy-cli or ComfyUI is required.

From the repository root, with Rust and Python 3.10+ available, run these
commands in a disposable development environment.

```powershell
python -m pip install ./native/media
$env:MODELVAULT_NATIVE = "1"
python -c "from modelvault_mcp_media import encode_v1; assert encode_v1(b'foo') == 'Zm9v'"
python -m pytest -q tests/test_native_media.py
cargo test --manifest-path native/media/Cargo.toml --release --locked
```

The optional build uses maturin and PyO3's stable CPython ABI. A wheel built
for a particular operating system and CPU architecture must match the host.
The standard Python install, development tools and MCP interface stay unchanged.
An unavailable extension produces a warning and the server uses Python.

Python still opens the file, bounds the read and checks its length. Only
immutable payloads of at least 4096 bytes go to Rust. The encoder releases
the GIL while encoding and uses `base64-simd` with runtime dispatch. Standard
padding and alphabet, file order, audio and image budgets and video handling
are unchanged. No file paths are passed to the extension.
