"""Tests for the updated workbook's required shift columns."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest

from deapp.application.exceptions import ExcelWriteError
from deapp.services.excel import workbook as workbook_service


def _column_number(column: str) -> int:
    """Convert an Excel column label such as ``N`` to its numeric index."""
    number = 0
    for character in column:
        number = number * 26 + ord(character.upper()) - ord("A") + 1
    return number


def _write_minimal_xlsx(path: Path) -> None:
    """Create a valid archive with the required workbook members."""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types />")
        archive.writestr("xl/workbook.xml", "<workbook />")


def _fake_excel_manager(
    *,
    invalid_header: tuple[str, str] | None = None,
) -> type:
    """Build a workbook facade with all configured tables and shift headers."""
    sheets: dict[str, SimpleNamespace] = {}
    for _, _, sheet_name, table_name in workbook_service.RECORD_WRITERS:
        shift_column = workbook_service.SHIFT_COLUMNS[(sheet_name, table_name)]
        shift_column_number = _column_number(shift_column)
        header_value = (
            "Product"
            if invalid_header == (sheet_name, shift_column)
            else "SHIFT"
        )
        table_range = SimpleNamespace(
            first_cell=SimpleNamespace(column=1),
            last_cell=SimpleNamespace(column=shift_column_number),
        )
        table = SimpleNamespace(range=table_range)

        def get_range(
            address: str,
            *,
            expected_address: str = f"{shift_column}1",
            value: str = header_value,
            column_number: int = shift_column_number,
        ) -> SimpleNamespace:
            return SimpleNamespace(
                column=column_number,
                value=value if address == expected_address else None,
            )

        sheets[sheet_name] = SimpleNamespace(
            tables={table_name: table},
            range=get_range,
        )

    class FakeExcelManager:
        def __init__(self, path: Path) -> None:
            self.workbook = SimpleNamespace(sheets=sheets)

        def __enter__(self) -> FakeExcelManager:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

    return FakeExcelManager


def test_validate_workbook_accepts_all_configured_shift_headers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "updated.xlsx"
    _write_minimal_xlsx(path)
    monkeypatch.setattr(
        workbook_service,
        "ExcelManager",
        _fake_excel_manager(),
    )

    workbook_service.validate_workbook(path)


def test_validate_workbook_rejects_a_misplaced_shift_header(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "wrong-layout.xlsx"
    _write_minimal_xlsx(path)
    monkeypatch.setattr(
        workbook_service,
        "ExcelManager",
        _fake_excel_manager(invalid_header=("GRANULATION", "L")),
    )

    with pytest.raises(ExcelWriteError, match="SHIFT header in column L"):
        workbook_service.validate_workbook(path)
