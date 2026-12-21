import random
import re

from bilatu.excerpt import excerpt, head_tail


def test_full_and_head_tail():
    page = "opening\n\n" + "words here\n\n" * 100 + "ending"
    for limit in (None, len(page)):
        assert excerpt(page, "words", limit) == (page, {"mode": "full", "chars_total": len(page)})
    text = head_tail(page, 180)
    left, count, right = re.fullmatch(r"(.*)\n\n\[… (\d+) characters omitted …\]\n\n(.*)", text, re.S).groups()
    assert page.startswith(left) and page.endswith(right)
    assert len(page) - len(left + right) == int(count)
    assert len(text) <= 180
    assert excerpt(page, "  ", 180)[0] == text


def test_ranked_sections():
    sections = [f"## Topic {i}\n\n" + ("solution" if i in (1, 10) else "ordinary") for i in range(20)]
    page = "Introduction.\n\n" + "\n\n".join(sections)
    expected = "\n\n".join(["# Guide", "Introduction.", "[… 1 section omitted …]", sections[1],
                             "[… 8 sections omitted …]", sections[10], "[… 9 sections omitted …]"])
    assert excerpt(page, "solutions", 200, "Guide") == (
        expected, {"mode": "query", "chars_total": len(page), "sections_total": 21, "sections_kept": 2})


def test_blocks_fences_tables_and_partial():
    table = "| A | B |\n| --- | --- |\n" + "| quartz | example |\n" * 68
    page = "Intro\n\n" + ("other " * 160 + "\n\n") * 5 + table
    text, info = excerpt(page, "quartz", 1700)
    assert table.strip() in text and info["sections_total"] > 3
    page = "Intro\n\n## One\n~~~\n# not a heading\n\n~~~\n\n## Quartz " + "crystal " * 200 + "\n\n## End"
    text, info = excerpt(page, "quartz", 280)
    assert info["sections_total"] == 4 and info["sections_kept"] == 1
    assert "## Quartz crystal" in text and len(text) <= 280


def test_no_match_determinism_and_budgets():
    page = "Intro\n\n" + "\n\n".join(f"## Section {i}\n\nSome facts about apples." for i in range(20))
    assert excerpt(page, "orange", 120) == (head_tail(page, 120), {
        "mode": "head_tail", "chars_total": len(page), "no_match": True})
    for limit in random.Random(197).choices(range(len(page)), k=120):
        result = excerpt(page, "apple", limit, "Guide")
        assert result == excerpt(page, "apple", limit, "Guide")
        assert max(len(result[0]), len(head_tail(page, limit))) <= limit


def test_single_oversize_paragraph_and_hidden_link_targets():
    page = "Quartz crystals grow slowly. " * 90
    text, info = excerpt(page, "crystal", 215)
    assert text.endswith(" […]") and page.startswith(text.removesuffix(" […]"))
    assert 190 < len(text) <= 215 and info["sections_kept"] == 1
    page = "Intro\n\n## One\n[Guide](/quartz)\n\n## Two\nhttps://example.org/quartz\n\n## End\n" + "text " * 80
    assert excerpt(page, "quartz", 100)[1]["no_match"]


def test_lead_after_opening_heading_is_kept():
    sections = "\n\n".join(f"## Part {i}\n\n" + f"filler words about topic {i}. " * 30 for i in range(12))
    page = "# Hedgehog care\n\nHedgehogs are small nocturnal mammals.\n\n" + sections + \
        "\n\n## Feeding\n\nFeed hedgehogs beetles and cat food."
    text, info = excerpt(page, "what do hedgehogs eat feeding", 1500, title="Hedgehog care")
    assert text.startswith("# Hedgehog care\n\nHedgehogs are small nocturnal mammals.")
    assert text.count("# Hedgehog care") == 1
    assert "Feed hedgehogs beetles" in text
    assert info["mode"] == "query" and len(text) <= 1500


def test_long_table_rows_are_picked_with_header():
    rows = "\n".join(f"| Country{i} | {i * 1000} |" for i in range(400))
    rows = rows.replace("| Country250 |", "| Germany |")
    page = "Intro paragraph about GDP.\n\n" + "\n\n".join(
        f"## Part {i}\n\nfiller text {i} " * 5 for i in range(5)) + \
        "\n\n## Table\n\n| Country | GDP |\n| --- | --- |\n" + rows
    text, info = excerpt(page, "Germany GDP", 3000)
    assert "| Germany | 250000 |" in text
    assert "| Country | GDP |\n| --- | --- |" in text
    assert len(text) <= 3000


def test_long_table_with_a_caption_line_is_split():
    # Wikipedia's GDP list: the caption sits right above the table with no blank line between.
    rows = "\n".join(f"| Country{i} | {i * 1000} |" for i in range(400))
    rows = rows.replace("| Country250 |", "| Germany |")
    page = "Intro paragraph about GDP.\n\n" + "\n\n".join(
        f"## Part {i}\n\nfiller text {i} " * 5 for i in range(5)) + \
        "\n\n## Table\n\nGDP estimate by country\n| Country | GDP |\n| --- | --- |\n" + rows
    for limit in (3000, 15000):
        text, info = excerpt(page, "Germany GDP", limit)
        assert "| Germany | 250000 |" in text
        assert "GDP estimate by country\n| Country | GDP |\n| --- | --- |" in text
        assert len(text) <= limit

    from bilatu.excerpt import _table_rows
    groups = list(_table_rows("GDP estimate by country\n| Country | GDP |\n| --- | --- |\n" + rows))
    assert len(groups) > 1
    for g in groups:
        assert g.startswith("GDP estimate by country\n| Country | GDP |\n| --- | --- |\n| Country")
        assert g.count("| --- | --- |") == 1


def test_title_containing_h1_is_not_repeated():
    page = "# `json` — JSON encoder\n\nLead.\n\n" + "\n\n".join(f"## S{i}\n\n" + "word " * 300 for i in range(6))
    text, _ = excerpt(page, "word", 2000, title="json — JSON encoder — Python 3.15 documentation")
    assert text.startswith("# `json` — JSON encoder")


def test_long_paragraph_keeps_answer_at_start_middle_and_end():
    filler = "General information. "
    answer = "The retry limit is 12."
    for before in (0, 75, 150):
        paragraph = f"{filler * before}{answer} {filler * (150 - before)}"
        page = f"# Manual\n\nOperations overview.\n\n## Settings\n\n{paragraph}\n\n## Appendix\n\nHistory."
        for budget in (500, 1000, 2000):
            text, info = excerpt(page, "retry limit", budget)
            assert len(text) <= budget
            assert text.index("Operations overview.") < text.index("## Settings") < text.index(answer)
            assert "omitted" in text and info["mode"] == "query"
            if before and len(filler) * before >= budget:
                assert "[…]" in text


def test_long_sentence_with_distant_matches_keeps_exact_phrase():
    page = ("## Settings\n\nRetry after failure " + "supplementary information " * 160
            + "retry limit is 12 with carryover " + "more detail " * 30 + ".")
    text, info = excerpt(page, "retry limit", 500)
    assert "retry limit is 12 with carryover" in text
    assert len(text) <= 500 and "## Settings" in text and info["sections_kept"] == 1
