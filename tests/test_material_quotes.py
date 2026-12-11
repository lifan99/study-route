"""教材引句在模型校验和持久化入口都应还原到同一份原文。"""

import json
import unittest

from study_route.agent.runtime import ModelUnavailable, _checked_reply
from study_route.evidence.adjudication import checked_quotes


def check_model(source, proposed, answer="我的原话", evidence="a1"):
    ref = {"passage_id": "p1", "quote": proposed}
    output = {
        "answer_excerpt_id": evidence,
        "sufficiency": "insufficient",
        "help_kind": "key_hint",
        "text": "请核对原页。",
        "support": [ref],
        "citations": [ref],
        "transfer_prompt": "",
    }
    return _checked_reply(
        json.dumps(output),
        answer,
        {"p1": ("id", source)},
        {},
        "比较读数",
        "",
        coverage="full",
        focus="比较读数",
    )


def check_store(source, proposed):
    passage = {
        "id": "id",
        "name": "记录.pdf",
        "material_id": "m",
        "version": "v",
        "page": 2,
        "text": source,
    }
    return checked_quotes([{"passage_id": "id", "quote": proposed}], {"id": passage})[0]


class MaterialQuoteTest(unittest.TestCase):
    def test_cites_original_span_in_displayed_and_background_evidence(self):
        cases = [
            (
                "记录：温度由 20\n  °C 升至 30 °C。",
                "温度由 20 °C 升至 30 °C",
                "温度由 20\n  °C 升至 30 °C",
            ),
            ("先看中\n  位数，再看均值。", "中位数", "中\n  位数"),
            ("看图，\n再比较。", "看图，再比较", "看图，\n再比较"),
            ("温度为 20\n °C。", "温度为 20°C", "温度为 20\n °C"),
            ("气温记录：Cafe\u0301。", "Café", "Cafe\u0301"),
            ("观察中位数。", "中位", "中位"),
            ("two\r\n  words", "two words", "two\r\n  words"),
            ("first\n\nparagraph", "first\n\nparagraph", "first\n\nparagraph"),
        ]
        for source, proposed, original in cases:
            with self.subTest(proposed=proposed):
                result = check_model(source, proposed)
                self.assertEqual(result.citations, [{"passage_id": "id", "quote": original}])
                self.assertEqual(result.support, result.citations)
                citation = check_store(source, proposed)
                self.assertEqual(
                    (citation["version"], citation["page"], citation["quote"]), ("v", 2, original)
                )

    def test_content_changes_are_rejected_at_both_boundaries(self):
        cases = [
            ("温度由 20\n°C 升至 30 °C。", "温度由 20 °C 升至 35 °C"),
            ("最低为 −20 °C。", "最低为 20 °C"),
            ("最低为 −20 °C。", "20 °C"),
            ("最低为 120 °C。", "20 °C"),
            ("最低为 − 20 °C。", " 20 °C"),
            ("记录：Cafe\u0301。", "Cafe"),
            ("见中\n\n位数一节。", "中位数"),
            ("first\n  \nparagraph", "first paragraph"),
            ("first\u2029paragraph", "first paragraph"),
            ("前面\f后面", "前面后面"),
            ("first\fpage", "first page"),
            ("先看 2 0 的各位数字。", "先看 20 的各位数字"),
            ("观察样本 A 的 1 海里与 2 海里。", "观察样本 A 的 2 海里"),
            ("面积为 x²。", "面积为 x2"),
            ("记录：H₂O。", "H2O"),
            ("符号：Å。", "A"),
            ("记录中留白。", "  \t"),
        ]
        for source, proposed in cases:
            with self.subTest(proposed=proposed):
                with self.assertRaises(ModelUnavailable):
                    check_model(source, proposed)
                with self.assertRaises(ValueError):
                    check_store(source, proposed)

    def test_first_invalid_number_suffix_does_not_hide_later_valid_quote(self):
        self.assertEqual(check_store("先测 −20 °C，再测 20\n  °C。", "20 °C")["quote"], "20\n  °C")

    def test_student_quote_still_requires_literal_original_wording(self):
        with self.assertRaises(ModelUnavailable):
            check_model("记录中位数。", "中位数", answer="我看中\n位数", evidence="我看中位数")


if __name__ == "__main__":
    unittest.main()
