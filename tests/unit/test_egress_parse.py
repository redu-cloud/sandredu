from sandredu.shim.egress import parse_http_host, parse_sni


def client_hello(name: str) -> bytes:
    """A minimal TLS 1.2 ClientHello with only the server_name extension."""
    import struct
    sni = name.encode()
    sn_list = struct.pack(">BH", 0, len(sni)) + sni
    ext = struct.pack(">HH", 0, len(sn_list) + 2) + struct.pack(">H", len(sn_list)) + sn_list
    body = b"\x03\x03" + b"\x00" * 32 + b"\x00" + struct.pack(">H", 2) + b"\x13\x01" + b"\x01\x00"
    body += struct.pack(">H", len(ext)) + ext
    hs = b"\x01" + struct.pack(">I", len(body))[1:] + body
    return b"\x16\x03\x01" + struct.pack(">H", len(hs)) + hs


def test_sni():
    assert parse_sni(client_hello("pypi.org")) == "pypi.org"
    assert parse_sni(b"GET / HTTP/1.1\r\n") is None
    assert parse_sni(b"\x16\x03\x01\x00") is None


def test_http_host():
    assert parse_http_host(b"GET / HTTP/1.1\r\nHost: example.com:8080\r\nUser-Agent: x\r\n\r\n") == "example.com"
    assert parse_http_host(b"\x16\x03\x01") is None
