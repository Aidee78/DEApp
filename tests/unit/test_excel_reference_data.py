"""Tests for loading workbook-backed conversion reference tables."""

from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from deapp.application.exceptions import ExcelWriteError
from deapp.services.excel import reference_data, utils


class FakeRange:
    def __init__(self, value: object) -> None:
        self.value = value

    def options(self, *, ndim: int) -> FakeRange:
        return self


class FakeTable:
    def __init__(
        self,
        headers: list[object],
        rows: list[list[object]] | None,
    ) -> None:
        self.header_row_range = FakeRange(headers)
        self.data_body_range = None if rows is None else FakeRange(rows)


class FakeExcelManager:
    def __init__(self, tables: dict[str, FakeTable]) -> None:
        self.workbook = type(
            "FakeWorkbook",
            (),
            {"sheets": {"DATA VALIDATION": type("FakeSheet", (), {"tables": tables})()}},
        )()
        self.save_progress = True

    def __enter__(self) -> FakeExcelManager:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def make_tables(
    *,
    products: FakeTable | None = None,
    production_lines: FakeTable | None = None,
    machines: FakeTable | None = None,
    pieces: FakeTable | None = None,
) -> dict[str, FakeTable]:
    return {
        "ProductsAndCode": products
        or FakeTable(["PRODUCT CODE", "PRODUCT"], [[5.0, " Product A "], ["06", "Product B"]]),
        "ProductionLine": production_lines
        or FakeTable(["LINE"], [[" Capsule "], ["Tablet"]]),
        "MachineAndLine": machines
        or FakeTable(["LINE", "MACHINE"], [["Capsule 1", "ALU/PVC 1"], ["Tablet", "ALU/ALU"]]),
        "PiecesPerCarton": pieces
        or FakeTable(["PRODUCT CODE", "PIECES PER CARTON"], [["5", 40.0], [6, 100]]),
    }


class ReferenceDataLoaderTests(TestCase):
    def setUp(self) -> None:
        self.original = (
            list(utils.PRODUCTION_LINES),
            dict(utils.PRODUCTS),
            dict(utils.MACHINE_BY_LINE),
            dict(utils.PRODUCT_PIECES_PER_CARTON),
        )

    def tearDown(self) -> None:
        utils.configure_reference_data(
            production_lines=self.original[0],
            products=self.original[1],
            machine_by_line=self.original[2],
            product_pieces_per_carton=self.original[3],
        )

    def load(self, tables: dict[str, FakeTable]):
        manager = FakeExcelManager(tables)
        with patch.object(reference_data, "ExcelManager", return_value=manager):
            result = reference_data.load_reference_data(Path("test.xlsx"))
        self.assertFalse(manager.save_progress)
        return result

    def test_loads_normalized_values_into_existing_constant_objects(self) -> None:
        production_lines_ref = utils.PRODUCTION_LINES
        products_ref = utils.PRODUCTS
        machine_by_line_ref = utils.MACHINE_BY_LINE
        pieces_ref = utils.PRODUCT_PIECES_PER_CARTON

        result = self.load(make_tables())

        self.assertEqual(result.production_lines, ["Capsule", "Tablet"])
        self.assertEqual(result.products, {"05": "Product A", "06": "Product B"})
        self.assertEqual(
            result.machine_by_line,
            {"Capsule 1": "ALU/PVC 1", "Tablet": "ALU/ALU"},
        )
        self.assertEqual(result.product_pieces_per_carton, {"05": 40, "06": 100})
        self.assertIs(utils.PRODUCTION_LINES, production_lines_ref)
        self.assertIs(utils.PRODUCTS, products_ref)
        self.assertIs(utils.MACHINE_BY_LINE, machine_by_line_ref)
        self.assertIs(utils.PRODUCT_PIECES_PER_CARTON, pieces_ref)
        self.assertTrue(all(isinstance(code, str) for code in utils.PRODUCTS))
        self.assertTrue(
            all(isinstance(count, int) for count in utils.PRODUCT_PIECES_PER_CARTON.values())
        )

    def test_invalid_later_table_does_not_partially_replace_constants(self) -> None:
        original_lines = list(utils.PRODUCTION_LINES)
        original_products = dict(utils.PRODUCTS)
        original_machines = dict(utils.MACHINE_BY_LINE)
        original_pieces = dict(utils.PRODUCT_PIECES_PER_CARTON)
        tables = make_tables(
            pieces=FakeTable(
                ["PRODUCT CODE", "PIECES PER CARTON"],
                [["07", 100.5]],
            ),
        )

        with self.assertRaises(ExcelWriteError):
            self.load(tables)

        self.assertEqual(utils.PRODUCTION_LINES, original_lines)
        self.assertEqual(utils.PRODUCTS, original_products)
        self.assertEqual(utils.MACHINE_BY_LINE, original_machines)
        self.assertEqual(utils.PRODUCT_PIECES_PER_CARTON, original_pieces)

    def test_missing_required_header_stops_loading(self) -> None:
        tables = make_tables(
            production_lines=FakeTable(["PRODUCTION LINE"], [["Capsule"]]),
        )

        with self.assertRaisesRegex(ExcelWriteError, "missing required column"):
            self.load(tables)

    def test_duplicate_product_code_after_normalization_is_rejected(self) -> None:
        tables = make_tables(
            products=FakeTable(
                ["PRODUCT CODE", "PRODUCT"],
                [[5, "Product A"], ["05", "Product B"]],
            ),
        )

        with self.assertRaisesRegex(ExcelWriteError, "duplicate product code"):
            self.load(tables)

    def test_fully_blank_rows_are_ignored(self) -> None:
        tables = make_tables(
            production_lines=FakeTable(["LINE"], [["Capsule"], [None]]),
        )

        result = self.load(tables)
        self.assertEqual(result.production_lines, ["Capsule"])

    def test_missing_required_value_in_mapping_table_is_rejected(self) -> None:
        tables = make_tables(
            machines=FakeTable(
                ["LINE", "MACHINE"],
                [["Capsule 1", "ALU/PVC 1"], ["Tablet", "  "]],
            ),
        )

        with self.assertRaisesRegex(ExcelWriteError, "blank or non-text"):
            self.load(tables)


if __name__ == "__main__":
    import unittest

    unittest.main()
