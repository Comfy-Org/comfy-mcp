//! Python retains ownership of the file handle and both size checks.
//! This module encodes an immutable byte slice, without any file or network I/O.
#![forbid(unsafe_code)]

use pyo3::prelude::*;
use pyo3::types::PyBytes;

fn encode(raw: &[u8]) -> String {
    base64_simd::STANDARD.encode_to_string(raw)
}

/// Encode with the standard alphabet, padding, and no line breaks.
#[pyfunction]
fn encode_v1(py: Python<'_>, raw: &Bound<'_, PyBytes>) -> String {
    // The Python call owns a reference to immutable bytes until we return.
    let bytes = raw.as_bytes();
    py.detach(|| encode(bytes))
}

#[pymodule]
fn modelvault_mcp_media(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(encode_v1, module)?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn standard_alphabet_and_padding() {
        for (input, expected) in [
            ("", ""),
            ("f", "Zg=="),
            ("fo", "Zm8="),
            ("foo", "Zm9v"),
            ("foob", "Zm9vYg=="),
            ("fooba", "Zm9vYmE="),
            ("foobar", "Zm9vYmFy"),
        ] {
            assert_eq!(encode(input.as_bytes()), expected);
        }
        assert_eq!(encode(&[0xfb, 0xff, 0xff, 0]), "+///AA==");
    }

    #[test]
    fn block_boundaries_and_unaligned_inputs() {
        let input: Vec<_> = (0..=255u8).cycle().take(1024).collect();
        for start in 0..32 {
            for n in 0..512 {
                let data = &input[start..start + n];
                let encoded = encode(data);
                assert_eq!(encoded.len(), n.div_ceil(3) * 4);
                assert_eq!(base64_simd::STANDARD.decode_to_vec(encoded).unwrap(), data);
            }
        }
    }
}
