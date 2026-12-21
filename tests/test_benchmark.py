from benchmark import BUDGETS, CASES, run


async def test_offline_quality_benchmark():
    report = await run()
    assert report["backend_calls"] == {"degoog": 1, "crw": 7}
    assert report["backend_failures"] == {"crw": 1}
    for case in CASES:
        page = report["pages"][case.name]
        assert page["ok"] and page["partial"] == case.partial
        assert page["missing_phrase"] == ("unverified" if case.partial else "absent")
        for budget in BUDGETS:
            sample = page["budgets"][budget]
            assert sample["output_chars"] <= budget
            assert sample["no_match"] == case.no_match
            assert sample["answer_retained"] is (True if case.answer else None)
            if case.name == "resources":
                assert sample["irrelevant_chars"] == 0


async def test_merged_search_improves_fixture_quality():
    fallback = (await run())["search"]
    report = await run("merge")
    merged = report["search"]
    assert merged["relevant_top_five"] > fallback["relevant_top_five"]
    assert merged["duplicate_rate_top_five"] == 0
    assert report["backend_calls"]["degoog"] == report["backend_calls"]["searxng"] == 1
