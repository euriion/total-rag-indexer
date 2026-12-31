from layout_chunker import Chunker, ChunkConfig
from layout_chunker.model import Block, Document
from layout_chunker.readings import annotate, is_korean_text, reading


def test_reads_place_names_and_common_words():
    assert annotate("江陵市龍岡洞 65의 3番地") == "江陵市龍岡洞(강릉시용강동) 65의 3番地(번지)"
    assert reading("寧越警察署管轄地域") == "영월경찰서관할지역"
    assert reading("旌善郡新東面禮美里") == "정선군신동면예미리"
    assert reading("江原道知事李龍") == "강원도지사이룡"
    assert (reading("比率"), reading("能率"), reading("年利率")) == ("비율", "능률", "연이율")


def test_units_after_a_number():
    assert annotate("1963年 12月, 1997年度豫算") == "1963年(년) 12月(월), 1997年度豫算(년도예산)"


def test_text_with_a_reading_is_left_alone():
    for s in ("개정(改正)안", "改正(개정)안", "한자가 없는 글"):
        assert annotate(s) == s


def test_only_korean_documents():
    assert is_korean_text(["숙박업법시행규칙중 다음과같이 改正한다"])
    assert not is_korean_text(["本公司章程第一条 总则"])
    assert not is_korean_text(["東京都の会社について説明します。한글"])


def doc():
    return Document([
        Block("heading", "3.江陵警察署管轄地域", level=1, page=1),
        Block("text", "江陵市城內洞을 中心으로 한 地域 " * 40, page=1),
        Block("table", rows=[["地名", "수량"], ["江陵", "3"]], page=1),
    ])


def test_chunks_carry_readings_within_the_limit_and_the_document_is_unchanged():
    d = doc()
    chunks = Chunker().chunk(d)
    assert all("강릉경찰서관할지역" in c.headings[0] and c.token_count <= 500 for c in chunks)
    assert "| 江陵(강릉) | 3 |" in chunks[-1].text
    assert "강릉" not in d.blocks[1].text and d.blocks[2].rows[1][0] == "江陵"


def test_readings_can_be_turned_off():
    assert not any("강릉" in c.text for c in Chunker(ChunkConfig(hanja_readings=False)).chunk(doc()))
