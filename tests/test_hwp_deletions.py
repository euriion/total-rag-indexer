import struct

from total_rag_indexer.convert.hwp_deletions import TrackedDeletions, _scan_section, deletion_warning, find_tracked_deletions


def rec(tag, level, data):
    return struct.pack("<I", tag | level << 10 | len(data) << 20) + data


def section(text, *ranges):
    body = rec(0x42, 0, b"\0" * 22) + rec(0x43, 1, text.encode("utf-16-le"))
    return body + rec(0x46, 1, b"".join(struct.pack("<III", a, b, kind << 24 | 1) for a, b, kind in ranges))


def scan(data):
    r = TrackedDeletions()
    _scan_section(data, r)
    return r


def test_deleted_text_is_found_and_insertions_are_not():
    r = scan(section("한도는 백만원 이백만원입니다\r", (4, 7, 0x11), (8, 12, 0x10)))
    assert (r.in_body, r.texts) == (1, ["백만원"])


def test_control_characters_take_eight_places():
    table = "\x0b" + "\0" * 6 + "\x0b"
    r = scan(section("앞" + table + "비밀뒤\r", (1, 11, 0x11)))
    assert (r.texts, r.objects) == (["비밀"], 1)


def test_only_blank_or_control_is_not_reported():
    assert scan(section("앞  뒤\r", (1, 3, 0x11))).in_body == 0


def test_broken_or_other_files_do_not_raise(tmp_path):
    for data in (b"", b"HWP Document File V3.00", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 2000):
        f = tmp_path / "a.hwp"
        f.write_bytes(data)
        assert find_tracked_deletions(f).unchecked and deletion_warning(f) is None
