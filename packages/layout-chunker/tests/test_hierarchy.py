

def test_restarted_table_numbers_do_not_nest_under_the_last_section():
    from layout_chunker.headings import assign_levels
    from layout_chunker.model import Block

    heads = ["Ⅱ. 부문별 동향", "1. 산업생산", "1-1. 광업", "10. 경기", "4-1. 수출입현황", "4-2. 수출", "5-1. 고용률"]
    blocks = [Block("heading", t) for t in heads]
    assign_levels(blocks)
    assert [b.level for b in blocks] == [1, 2, 3, 2, 2, 2, 2]
