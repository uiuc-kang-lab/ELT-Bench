"""Controls over synthetic results. No published task data is needed."""

import tempfile
import unittest
from pathlib import Path

import pandas as pd
from eva_stage2 import compare_frames, read_comparison_csv


def frame(ids, amounts):
    return pd.DataFrame({"id": ids, "amount": amounts}, dtype=str)


class TypedComparison(unittest.TestCase):
    def compare(self, gold, candidate, expected, rule="typed"):
        verdict = compare_frames(gold, candidate, ["id"], rule)
        self.assertIs(verdict["match"], expected)
        self.assertEqual(verdict["rule"], rule)
        return verdict

    def test_ties_are_independent_of_output_order_case_and_extra_columns(self):
        gold = pd.DataFrame({"id": ["a", "a", "b"], "one": ["2", "1", "3"], "two": ["x", "y", "z"]})
        other = gold.iloc[::-1, ::-1].rename(columns=str.upper).assign(extra=["3", "1", "2"])
        self.compare(gold, other, True)
        self.compare(gold, other.iloc[[0, 0, 2]], False)
        self.compare(gold, other.drop(columns="ONE"), False)
        self.compare(gold, other.iloc[1:], False)
        self.compare(gold, other.iloc[[0, 1, 2, 0]], False)
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            self.compare(gold, other.assign(id="unexpected"), False)

    def test_keys_keep_precision_padding_and_nulls(self):
        pairs = [
            ("9007199254740993", "9007199254740992", False),
            ("9007199254740993", "9.007199254740992E15", False),
            ("9007199254740993", "9.007199254740993E15", True),
            ("1234567890123456789012345678901.00", "1234567890123456789012345678900", False),
            ("00042", "42", False),
            ("42", "42.00", True),
            ("1.25", "1.251", False),
            ("AA", "aa", False),
            ("1e2", "100", True),
            ("0", "-0.00", True),
            ("1e10", "1e10 ", False),
            ("42", None, False),
            ("00.2", "0.2", False),
        ]
        for first, second, match in pairs:
            with self.subTest(first=first, second=second):
                self.compare(
                    frame([first, "W", None], ["3", "4", "5"]),
                    frame([None, "W", second], ["5", "4", "3"]),
                    match,
                )

    def test_rule_keeps_tolerances_only_where_requested(self):
        gold = frame(["52000"], ["9000"])
        self.compare(gold, frame(["52001"], ["9000"]), False)
        self.compare(gold, frame(["52000"], ["9001"]), False)
        self.compare(gold, frame(["52001"], ["9001"]), True, "rtol")
        self.compare(frame(["2"], ["3.245"]), frame(["2.0"], ["3.25"]), True)
        self.compare(frame(["2"], ["3.245"]), frame(["2.0"], ["3.63"]), False)
        with self.assertRaisesRegex(ValueError, "reference sort key"):
            compare_frames(gold, gold, ["bad"])

    def test_literal_missing_value_words_are_text(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(tmp) / "test.csv"
        path.write_text("id,col\n1,\n")
        gold = read_comparison_csv(path)
        for value in ("NA", "NULL", "N/A", "NaN", "None"):
            path.write_text("id,col\n1," + value + "\n")
            self.compare(gold, read_comparison_csv(path), False)
        path.write_text("id,id\na,b\n")
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            read_comparison_csv(path)
