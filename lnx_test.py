"""Regression tests for LNX -> D64 conversion (reference: STARLYNX.PAS)."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tools

FILES = [(b"FULL", bytes(range(254))), (b"PART", bytes((i * 7) & 0xFF for i in range(300)))]


def make_lnx(prefix):
    entries = bytearray()
    for name, data in FILES:
        blocks = (len(data) + 253) // 254
        last = len(data) - (blocks - 1) * 254 + 1
        entries += name.ljust(16, b"\xA0") + b"\r " + str(blocks).encode() + b" \r"
        entries += b"P\r " + str(last).encode() + b" \r"
    header = prefix + b" 1 *STAR LYNX\r " + str(len(FILES)).encode() + b" \r" + entries
    header += b"\x00" * (-len(header) % 254)
    data = b"".join(d + b"\x00" * (-len(d) % 254) for _, d in FILES)
    return bytes(header) + data


def read_file(d64, track, sector):
    data = bytearray()
    last = 0
    while track:
        off = tools._lnx_ts_to_offset(track, sector)
        last = d64[off + 1]
        data += d64[off + 2:off + 256]
        track, sector = d64[off], d64[off + 1]
    return bytes(data[:len(data) - 254 + last - 1]) if last else b""


def test_lnx_roundtrip(tmp_path):
    for prefix in (b"", b"\x00\x00\x00\r"):
        buf = make_lnx(prefix)
        _, num, _, entries = tools._lnx_parse(buf)
        assert num == len(FILES)
        for entry, (_, data) in zip(entries, FILES):
            assert entry.total_bytes == len(data)
            assert buf[entry.data_offset:entry.data_offset + entry.total_bytes] == data

        src = tmp_path / "test.lnx"
        out = tmp_path / "test.d64"
        src.write_bytes(buf)
        assert tools.lnx_to_d64(str(src), str(out)) == 0

        d64 = out.read_bytes()
        base = tools._lnx_ts_to_offset(18, 1)
        for i, (_, data) in enumerate(FILES):
            entry = base + i * 32
            assert d64[entry + 2] == 0x82
            assert read_file(d64, d64[entry + 3], d64[entry + 4]) == data


def test_lnx_rel(tmp_path):
    # Lynx REL: one side sector is stored before the data blocks (cbmconvert lynx.c)
    data = bytes(range(256))
    entry = b"REL".ljust(16, b"\xA0") + b"\r 3 \rR\r 64 \r 3 \r"
    header = b"\x00\x00\x00\r 1 *STAR LYNX\r 1 \r" + entry
    header += b"\x00" * (-len(header) % 254)
    buf = header + bytes(254) + data[:254] + data[254:].ljust(254, b"\x00")

    _, _, _, entries = tools._lnx_parse(buf)
    assert entries[0].total_bytes == len(data)
    assert entries[0].side_sectors == 1

    src = tmp_path / "rel.lnx"
    out = tmp_path / "rel.d64"
    src.write_bytes(buf)
    assert tools.lnx_to_d64(str(src), str(out)) == 0

    d64 = out.read_bytes()
    base = tools._lnx_ts_to_offset(18, 1)
    assert d64[base + 2] == 0x84
    assert read_file(d64, d64[base + 3], d64[base + 4]) == data
    ss_off = tools._lnx_ts_to_offset(d64[base + 21], d64[base + 22])
    assert d64[ss_off + 3] == 64
    assert (d64[ss_off + 16], d64[ss_off + 17]) == (d64[base + 3], d64[base + 4])


def test_zipcode_rejects_wrong_track(tmp_path):
    part = tmp_path / "1!bad.prg"
    part.write_bytes(b"\xFE\x03AB" + bytes([2, 0]) + bytes(256))
    try:
        with open(tmp_path / "bad.d64", "wb") as image:
            tools._zipcode_convert_file(str(part), image, 1, 8)
    except ValueError:
        pass
    else:
        raise AssertionError("wrong track was accepted")


def test_zipcode_roundtrip(tmp_path):
    image = tmp_path / "disk.d64"
    image.write_bytes(bytes(174848))
    base = tmp_path / "disk.prg"
    status, files = tools.d64_to_zipcode(str(image), str(base), disk_id=b"64")
    assert status == 0 and len(files) == 4
    out = tmp_path / "back.d64"
    assert tools.zipcode_to_d64(str(base), str(out)) == 0
    assert out.read_bytes() == image.read_bytes()


def test_d64_filename_keeps_inner_dots_and_underscores_spaces():
    assert tools.d64_filename("o.run_p+3h-3ad", ".prg") == "o.run_p+3h-3ad.d64"
    assert tools.d64_filename("my game.prg", ".prg") == "my_game.d64"
    assert tools.d64_filename("my game.LNX.PRG", ".lnx.prg", ".lnx", ".prg") == "my_game.d64"


def test_zipcode_end_marker(tmp_path):
    part = tmp_path / "1!ok.prg"
    sectors = b"".join(bytes([0x41, s, 0]) for s in range(21))
    end = bytes([tools.ZIPCODE_END_MARKER_TRACK | 0x40, tools.ZIPCODE_END_MARKER_SECTOR])
    part.write_bytes(b"\xFE\x03AB" + sectors + end)
    out = tmp_path / "ok.d64"
    with open(out, "wb") as image:
        tools._zipcode_convert_file(str(part), image, 1, 1)
    assert out.read_bytes()[:256] == bytes(256)
