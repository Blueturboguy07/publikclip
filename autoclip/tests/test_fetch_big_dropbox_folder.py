"""Dropbox folders too big to download whole: only the first videos are taken from the arriving zip."""

import struct
import zlib

import pytest

from autoclip import fetch


def member(name, data, *, described=True, zip64=True, bad_crc=False, method=0):
    n = name.encode()
    crc = zlib.crc32(data) ^ (1 if bad_crc else 0)
    if described:
        size = 0xFFFFFFFF if zip64 else 0
        head = struct.pack("<4sHHHHHIIIHH", b"PK\x03\x04", 45, 8, method, 0, 0, 0, size, size, len(n), 0)
        tail = b"PK\x07\x08" + struct.pack("<IQQ" if zip64 else "<III", crc, len(data), len(data))
        return head + n + data + tail
    return struct.pack("<4sHHHHHIIIHH", b"PK\x03\x04", 20, 0, method, 0, 0, crc, len(data), len(data), len(n), 0) + n + data


def pieces(blob, size):
    return iter([blob[i:i + size] for i in range(0, len(blob), size)])


A = b"first" * 900 + b"PK\x07\x08 looks like the end but is not" + b"x" * 700
B = b"second" * 1200


@pytest.mark.parametrize("chunk", [1, 7, 64, 1000, 10**6])
@pytest.mark.parametrize("zip64", [True, False])
def test_first_videos_are_taken_whole(tmp_path, chunk, zip64):
    if chunk == 1:
        a, b = A[:400] + b"PK\x07\x08" + A[:50], B[:200]
    else:
        a, b = A, B
    blob = (member("/", b"", described=False) + member("Set/one.mp4", a, zip64=zip64) + member("notes.txt", b"no", zip64=zip64)
            + member("two.mov", b, described=False) + member("three.mp4", b"never", zip64=zip64))
    out = fetch._zip_stream_videos(pieces(blob, chunk), tmp_path, max_items=2, max_bytes=10**9)
    assert [p.name for p in out] == ["one.mp4", "two.mov"]
    assert [p.read_bytes() for p in out] == [a, b]
    assert not list(tmp_path.glob("*.part"))


def test_a_file_cut_off_or_damaged_is_not_kept(tmp_path):
    blob = member("one.mp4", B) + member("two.mp4", B * 50)
    out = fetch._zip_stream_videos(pieces(blob, 500), tmp_path, max_items=5, max_bytes=len(B) + 5000)
    assert [p.name for p in out] == ["one.mp4"]
    assert fetch._zip_stream_videos(pieces(member("bad.mp4", B, bad_crc=True), 500), tmp_path / ".", max_items=5, max_bytes=10**9) == []
    assert sorted(p.name for p in tmp_path.iterdir()) == ["one.mp4"]


def test_compressed_or_foreign_data_yields_nothing(tmp_path):
    assert fetch._zip_stream_videos(pieces(member("a.mp4", B, method=8), 99), tmp_path, max_items=5, max_bytes=10**9) == []
    assert fetch._zip_stream_videos(iter([b"<html>no zip</html>" * 9]), tmp_path, max_items=5, max_bytes=10**9) == []
    assert list(tmp_path.iterdir()) == []


def test_a_space_inside_the_query_is_removed():
    u = fetch.dropbox_download_url("https://www.dropbox.com/scl/fo/a/b?%20rlkey=k&st=s&dl=0")
    assert u == "https://www.dropbox.com/scl/fo/a/b?rlkey=k&st=s&dl=1"
