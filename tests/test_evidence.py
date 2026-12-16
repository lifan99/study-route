from study_route.evidence.rules import assess_answer


def test_rule_owns_which_hints_support_the_decision():
    evidence = assess_answer(
        "sufficient", {"planned": "not_delivered", "unknown": "uncertain", "shown": "delivered"}
    )
    assert evidence.status == "assisted"
    assert evidence.key_hint_ids == ("unknown", "shown")
