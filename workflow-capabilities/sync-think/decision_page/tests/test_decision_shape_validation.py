"""Validate the decision document shape and comparison ranges."""

from pathlib import Path
import sys
import unittest

ROOT = next(
    parent for parent in Path(__file__).resolve().parents if (parent / ".git").exists()
)
DECISION_PAGE_DIRECTORY = ROOT / "workflow-capabilities" / "sync-think" / "decision_page"
sys.path.insert(0, str(DECISION_PAGE_DIRECTORY))
import decision_page  # noqa: E402
from test_decision_page import decision_at, valid_decisions  # noqa: E402


class DecisionShapeValidationTest(unittest.TestCase):
    def test_each_object_level_requires_exact_fields(self):
        missing_footnote = decision_at(
            ("footnotes",), [{"lines": ["No action needed."]}]
        )
        extra_footnote = decision_at(
            ("footnotes",),
            [{"title": "Keep in mind", "lines": ["No action needed."], "legacy": True}],
        )
        cases = [
            (decision_at(("intro",)), "intro"),
            (decision_at(("groups", 0, "notes")), "notes"),
            (decision_at(("groups", 0, "items", 0, "lines")), "lines"),
            (missing_footnote, "title"),
            (extra_footnote, "legacy"),
            (decision_at(("groups", 0, "items", 0, "compare")), "compare"),
            (decision_at(("groups", 0, "items", 0, "details")), "details"),
        ]

        for decisions, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(ValueError) as context:
                    decision_page.validate_decisions(decisions)
                self.assertIn(expected, str(context.exception))

    def test_details_accepts_null_and_a_complete_object(self):
        null_details = valid_decisions()
        self.assertIs(decision_page.validate_decisions(null_details), null_details)

        decision = valid_decisions()
        decision["groups"][0]["items"][0]["details"] = {
            "title": "补充条目 2 条",
            "lines": ["alpha：第一条。", "beta：第二条。"],
        }
        self.assertIs(decision_page.validate_decisions(decision), decision)

    def test_details_rejects_missing_extra_and_invalid_fields(self):
        cases = (
            ("extra", {"title": "更多", "lines": ["条目。"], "extra": True}, "extra"),
            ("non-object", ["条目。"], "details"),
            ("missing-title", {"lines": ["条目。"]}, "title"),
            ("empty-title", {"title": " ", "lines": ["条目。"]}, "title"),
            ("non-string-title", {"title": 7, "lines": ["条目。"]}, "title"),
            ("missing-lines", {"title": "更多"}, "lines"),
            ("non-array-lines", {"title": "更多", "lines": "条目。"}, "lines"),
            ("empty-lines", {"title": "更多", "lines": []}, "lines"),
            ("empty-line", {"title": "更多", "lines": [""]}, "lines[0]"),
            ("non-string-line", {"title": "更多", "lines": [7]}, "lines[0]"),
        )
        for label, details, expected in cases:
            with self.subTest(label=label):
                decision = decision_at(
                    ("groups", 0, "items", 0, "details"), details
                )
                with self.assertRaises(ValueError) as context:
                    decision_page.validate_decisions(decision)
                self.assertIn(expected, str(context.exception))

    def test_compare_accepts_null_and_block_array_with_an_empty_after(self):
        null_compare = valid_decisions()
        decision_page.validate_decisions(null_compare)

        deleted_compare = valid_decisions()
        deleted_compare["groups"][0]["items"][0]["compare"] = [
            {"lines": "guide.md:1-1", "before": "A paragraph to remove.", "after": ""},
        ]
        self.assertIs(
            decision_page.validate_decisions(deleted_compare), deleted_compare
        )

    def test_compare_rejects_invalid_shapes_and_ranges(self):
        cases = (
            ("not an array", "compare 必须是非空数组或 null"),
            ([], "compare 必须是非空数组或 null"),
            ({"before": "Before.", "after": "After."}, "compare 必须是非空数组或 null"),
            ([{"before": "Before.", "after": "After."}], "缺少字段 lines"),
            ([{"lines": "guide.md:1-1", "before": "Before."}], "缺少字段 after"),
            (
                [
                    {
                        "lines": "guide.md:1-1",
                        "before": "Before.",
                        "after": "After.",
                        "extra": 1,
                    }
                ],
                "多余字段 extra",
            ),
            (
                [{"lines": "guide.md:1-1", "before": "", "after": "After."}],
                "before 必须是非空字符串",
            ),
            (
                [{"lines": "guide.md:1-1", "before": 7, "after": "After."}],
                "before 必须是非空字符串",
            ),
            (
                [{"lines": "guide.md:1-1", "before": "Before.", "after": 7}],
                "after 必须是字符串",
            ),
            ([None], "必须是对象"),
            (
                [{"lines": "guide.md:1", "before": "Before.", "after": "After."}],
                "行范围",
            ),
            (
                [{"lines": "guide.md:0-1", "before": "Before.", "after": "After."}],
                "行范围",
            ),
            (
                [{"lines": "guide.md:2-1", "before": "Before.", "after": "After."}],
                "行范围",
            ),
            (
                [
                    {"lines": "guide.md:1-1", "before": "First.", "after": "First."},
                    {"lines": "other.md:2-2", "before": "Second.", "after": "Second."},
                ],
                "同一个路径",
            ),
            (
                [
                    {"lines": "guide.md:2-2", "before": "First.", "after": "First."},
                    {"lines": "guide.md:1-1", "before": "Second.", "after": "Second."},
                ],
                "起始行递增",
            ),
            (
                [
                    {"lines": "guide.md:1-3", "before": "First.", "after": "First."},
                    {"lines": "guide.md:3-4", "before": "Second.", "after": "Second."},
                ],
                "不能重叠",
            ),
        )
        for compare, expected in cases:
            with self.subTest(compare=compare):
                decisions = decision_at(
                    ("groups", 0, "items", 0, "compare"), compare
                )
                with self.assertRaises(ValueError) as context:
                    decision_page.validate_decisions(decisions)
                self.assertIn(expected, str(context.exception))

    def test_text_fields_are_nonempty_strings_at_every_level(self):
        fields = (
            (("title",), " ", "title"),
            (("intro", 0), "", "intro[0]"),
            (("groups", 0, "title"), "", "groups[0].title"),
            (("groups", 0, "notes"), [" "], "groups[0].notes[0]"),
            (("groups", 0, "items", 0, "id"), "", "groups[0].items[0].id"),
            (("groups", 0, "items", 0, "title"), "", "groups[0].items[0].title"),
            (
                ("groups", 0, "items", 0, "lines", 0),
                "",
                "groups[0].items[0].lines[0]",
            ),
            (
                ("groups", 0, "items", 0, "options", 1),
                " ",
                "groups[0].items[0].options[1]",
            ),
            (
                ("groups", 0, "items", 0, "recommended"),
                " ",
                "groups[0].items[0].recommended",
            ),
        )
        cases = [
            (decision_at(path, value), expected) for path, value, expected in fields
        ]
        for field, expected in (
            ("title", "footnotes[0].title"),
            ("lines", "footnotes[0].lines[0]"),
        ):
            decisions = decision_at(
                ("footnotes",),
                [{"title": "Keep in mind", "lines": ["No action needed."]}],
            )
            value = "" if field == "title" else [""]
            decisions["footnotes"][0][field] = value
            cases.append((decisions, expected))

        for decisions, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(ValueError) as context:
                    decision_page.validate_decisions(decisions)
                self.assertIn(expected, str(context.exception))

    def test_arrays_must_have_their_documented_types(self):
        fields = (
            (("intro",), "intro"),
            (("groups",), "groups"),
            (("footnotes",), "footnotes"),
            (("groups", 0, "notes"), "notes"),
            (("groups", 0, "items"), "items"),
            (("groups", 0, "items", 0, "lines"), "lines"),
            (("groups", 0, "items", 0, "options"), "options"),
        )
        cases = [
            (decision_at(path, "not an array"), expected)
            for path, expected in fields
        ]

        for decisions, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(ValueError) as context:
                    decision_page.validate_decisions(decisions)
                self.assertIn(expected, str(context.exception))
