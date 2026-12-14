import csv
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.validate_csv import ValidationError, validate_files


ROOT = Path(__file__).resolve().parents[1]
FLIGHTS = ROOT / "data" / "flights.csv"
TUG = ROOT / "data" / "tug.csv"


def modified_copy(source, directory, row_index, column, value):
    with source.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream))
    rows[row_index][rows[0].index(column)] = value
    destination = Path(directory) / source.name
    with destination.open("w", encoding="utf-8", newline="") as stream:
        csv.writer(stream).writerows(rows)
    return destination


class ValidateCsvTests(unittest.TestCase):
    def test_original_fixtures(self):
        self.assertEqual(validate_files(FLIGHTS, TUG), (49, 49))

    def test_rejects_invalid_values(self):
        cases = [
            (FLIGHTS, 0, "etd", "departure_time", "unexpected CSV header"),
            (FLIGHTS, 1, "etd", "2026-12-14T12:00:00", "UTC offset"),
            (FLIGHTS, 1, "uld_ready", "yes", "uld_ready"),
            (FLIGHTS, 1, "uld_id", "ULD99", "first ULD"),
            (FLIGHTS, 2, "stand", "A2", "multiple aircraft stands"),
            (FLIGHTS, 1, "stand", "A4", "stand A1, A2 or A3"),
            (TUG, 1, "enc_l", "1.5", "nonnegative integer"),
            (TUG, 1, "state", "FLYING", "unknown state"),
            (TUG, 1, "task_id", "TASK002", "incorrect task_id"),
            (TUG, 2, "uld_match", "false", "uld_match must be true"),
            (TUG, 6, "uld_match", "true", "uld_match must be false"),
            (TUG, 14, "uld_match", "", "without RFID"),
        ]
        for source, index, column, value, message in cases:
            with self.subTest(file=source.name, row=index, column=column):
                with tempfile.TemporaryDirectory() as directory:
                    bad = modified_copy(source, directory, index, column, value)
                    flights, tug = (bad, TUG) if source == FLIGHTS else (FLIGHTS, bad)
                    with self.assertRaisesRegex(ValidationError, message):
                        validate_files(flights, tug)

    def test_cli_rejects_bad_copy_with_line_number(self):
        with tempfile.TemporaryDirectory() as directory:
            bad = modified_copy(TUG, directory, 1, "state", "FLYING")
            result = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "validate_csv.py"), "--tug", str(bad)],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 1)
        self.assertIn("SIMULATED validation failed", result.stderr)
        self.assertIn("tug.csv:2: unknown state 'FLYING'", result.stderr)
