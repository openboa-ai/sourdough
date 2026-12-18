"""Pure fail-closed TLS `ClientHello` SNI extractor for HTTPS `CONNECT` tunnels."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Final, Literal

from sourdough.domain.policy import normalize_dns_hostname

# Single RFC 8446 max TLSPlaintext record (16,384B payload + 5B header).
MAX_TLS_CLIENT_HELLO_BYTES: Final[int] = 16 * 1024 + 5
_MAX_CLIENT_HELLO_RECORDS: Final[int] = 16
_TLS_CONTENT_HANDSHAKE: Final[int] = 0x16
_TLS_HANDSHAKE_CLIENT_HELLO: Final[int] = 0x01
_TLS_EXT_SERVER_NAME: Final[int] = 0x0000
_TLS_SNI_HOST_NAME: Final[int] = 0x00
# Reject Encrypted Client Hello (RFC 9849 + drafts) so encrypted inner SNI cannot mask host.
_FORBIDDEN_ECH_EXTENSIONS: Final[frozenset[int]] = frozenset(
    {0xFE0A, 0xFE0B, 0xFE0C, 0xFE0D, 0xFFCE}
)


@dataclass(frozen=True, slots=True)
class TlsClientHelloProgress:
    """Incremental parse result for buffered TLS `ClientHello` wire bytes."""

    status: Literal["need_more", "valid", "invalid"]
    sni: str | None = None


def _parse_sni_extension(ext_data: bytes) -> str | None:
    if len(ext_data) < 5:
        return None
    list_len = struct.unpack_from("!H", ext_data, 0)[0]
    if list_len != len(ext_data) - 2:
        return None
    name_type = ext_data[2]
    name_len = struct.unpack_from("!H", ext_data, 3)[0]
    if name_type != _TLS_SNI_HOST_NAME or name_len == 0 or 3 + name_len != list_len:
        return None
    try:
        raw_host = ext_data[5 : 5 + name_len].decode("ascii")
    except UnicodeDecodeError:
        return None
    return normalize_dns_hostname(raw_host)


def _parse_extensions_sni(ext_bytes: bytes) -> str | None:
    pos = 0
    sni: str | None = None
    while pos < len(ext_bytes):
        if pos + 4 > len(ext_bytes):
            return None
        ext_type, ext_len = struct.unpack_from("!HH", ext_bytes, pos)
        pos += 4
        if pos + ext_len > len(ext_bytes) or ext_type in _FORBIDDEN_ECH_EXTENSIONS:
            return None
        if ext_type == _TLS_EXT_SERVER_NAME:
            if sni is not None:
                return None
            sni = _parse_sni_extension(ext_bytes[pos : pos + ext_len])
            if sni is None:
                return None
        pos += ext_len
    return sni


def _skip_prefixed_field(
    buf: bytes, pos: int, *, width: Literal[1, 2], min_len: int, max_len: int
) -> int | None:
    if pos + width > len(buf):
        return None
    length = buf[pos] if width == 1 else struct.unpack_from("!H", buf, pos)[0]
    if length < min_len or length > max_len or pos + width + length > len(buf):
        return None
    return pos + width + length


def _extract_client_hello_extensions(body: bytes) -> bytes | None:
    if len(body) < 35 or body[0] != 0x03 or body[1] not in {0x01, 0x02, 0x03}:
        return None
    pos = _skip_prefixed_field(body, 34, width=1, min_len=0, max_len=32)
    if pos is None:
        return None
    cs_start = pos
    pos = _skip_prefixed_field(body, pos, width=2, min_len=2, max_len=len(body))
    if pos is None or (pos - cs_start - 2) % 2 != 0:
        return None
    pos = _skip_prefixed_field(body, pos, width=1, min_len=1, max_len=255)
    if pos is None or pos + 2 > len(body):
        return None
    ext_total = struct.unpack_from("!H", body, pos)[0]
    return body[pos + 2 :] if pos + 2 + ext_total == len(body) else None


def _parse_tls_record_header(
    wire: bytes, pos: int
) -> tuple[Literal["ok", "need_more", "invalid"], int]:
    if wire[pos] != _TLS_CONTENT_HANDSHAKE:
        return "invalid", 0
    if len(wire) - pos < 5:
        return "need_more", 0
    if wire[pos + 1] != 0x03 or wire[pos + 2] > 0x03:
        return "invalid", 0
    rec_len = struct.unpack_from("!H", wire, pos + 3)[0]
    if rec_len == 0 or pos + 5 + rec_len > MAX_TLS_CLIENT_HELLO_BYTES:
        return "invalid", 0
    return ("need_more", 0) if pos + 5 + rec_len > len(wire) else ("ok", rec_len)


def _evaluate_handshake_bytes(hs: bytes) -> TlsClientHelloProgress | None:
    if hs and hs[0] != _TLS_HANDSHAKE_CLIENT_HELLO:
        return TlsClientHelloProgress("invalid")
    if len(hs) < 4:
        return None
    hs_len = int.from_bytes(hs[1:4], "big")
    if hs_len < 42 or hs_len > MAX_TLS_CLIENT_HELLO_BYTES or len(hs) > 4 + hs_len:
        return TlsClientHelloProgress("invalid")
    if len(hs) < 4 + hs_len:
        return None
    ext = _extract_client_hello_extensions(hs[4 : 4 + hs_len])
    sni = _parse_extensions_sni(ext) if ext is not None else None
    return (
        TlsClientHelloProgress("valid", sni=sni)
        if sni is not None
        else TlsClientHelloProgress("invalid")
    )


def inspect_tls_client_hello(wire: bytes) -> TlsClientHelloProgress:
    """Parse bounded TLS record(s) and extract the validated ClientHello SNI hostname."""
    if not wire:
        return TlsClientHelloProgress("need_more")
    if len(wire) > MAX_TLS_CLIENT_HELLO_BYTES:
        return TlsClientHelloProgress("invalid")
    pos = 0
    records = 0
    hs = bytearray()
    while pos < len(wire):
        records += 1
        if records > _MAX_CLIENT_HELLO_RECORDS:
            return TlsClientHelloProgress("invalid")
        rec_state, rec_len = _parse_tls_record_header(wire, pos)
        if rec_state != "ok":
            return TlsClientHelloProgress(rec_state)
        hs.extend(wire[pos + 5 : pos + 5 + rec_len])
        pos += 5 + rec_len
        if (verdict := _evaluate_handshake_bytes(bytes(hs))) is not None:
            return verdict
    return TlsClientHelloProgress(
        "invalid" if len(wire) >= MAX_TLS_CLIENT_HELLO_BYTES else "need_more"
    )
