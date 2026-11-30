"""Tests for values serialized at the Excel writer boundary."""

from datetime import datetime, time
from types import SimpleNamespace

import pytest

from deapp.models.excel.field import FlaggedValue
from deapp.services.excel_writer.serialization import to_excel_value
from deapp.services.excel_writer.writer import ExcelManager


def test_to_excel_value_converts_time_to_fraction_of_day() -> None:
    """A clock time becomes the numeric fraction Excel stores for that time."""
    assert to_excel_value(time(12, 18)) == pytest.approx(0.5125)


@pytest.mark.parametrize(
    "value",
    [None, datetime(2026, 11, 23), "label", 12.5],
)
def test_to_excel_value_preserves_values_that_are_not_times(
    value: object,
) -> None:
    """Dates and ordinary cell values pass through without conversion."""
    assert to_excel_value(value) is value


def test_blending_writer_serializes_time_fields_before_cell_write() -> None:
    """Blending clock and duration values are serialized before cell writes."""
    fields = {
        name: FlaggedValue(None)
        for name in (
            "date",
            "line",
            "product",
            "batch_number",
            "officer",
            "start_time",
            "stop_time",
            "idle_time",
            "quantity_kg",
            "drums",
            "status",
            "remarks",
            "shift",
        )
    }
    fields["start_time"] = FlaggedValue(time(12, 18), 0)
    fields["stop_time"] = FlaggedValue(time(13, 0), 1)
    fields["idle_time"] = FlaggedValue(time(0, 30), 2)
    fields["shift"] = FlaggedValue("Night", 0)
    record = SimpleNamespace(**fields)

    written_cells: dict[str, SimpleNamespace] = {}

    def get_cell(address: str) -> SimpleNamespace:
        return written_cells.setdefault(
            address,
            SimpleNamespace(
                font=SimpleNamespace(),
                api=SimpleNamespace(Font=SimpleNamespace()),
            ),
        )

    manager = ExcelManager.__new__(ExcelManager)
    manager._get_worksheet = lambda worksheet: SimpleNamespace(range=get_cell)
    manager._next_row = lambda **kwargs: 12

    manager.write_blending_record(record)

    assert written_cells["F12"].value == pytest.approx(0.5125)
    assert written_cells["G12"].value == pytest.approx(13 / 24)
    assert written_cells["H12"].value == pytest.approx(0.5 / 24)
    assert written_cells["N12"].value == "Night"


@pytest.mark.parametrize(
    ("writer_name", "expected_shift_column"),
    [
        ("write_blending_record", "N"),
        ("write_blistering_record", "M"),
        ("write_coating_record", "L"),
        ("write_compression_record", "L"),
        ("write_dispensing_record", "M"),
        ("write_filling_record", "O"),
        ("write_granulation_record", "L"),
        ("write_overprinting_record", "P"),
        ("write_packaging_record", "M"),
        ("write_sifting_record", "M"),
    ],
)
def test_record_writers_write_shift_to_updated_workbook_column(
    writer_name: str,
    expected_shift_column: str,
) -> None:
    """Every activity writer stores its shift in the updated table column."""
    field_names = (
        "date",
        "line",
        "machine",
        "product",
        "batch_number",
        "officer",
        "start_time",
        "stop_time",
        "idle_time",
        "quantity_kg",
        "quantity_tabs",
        "dispensing_room",
        "output",
        "drums",
        "status",
        "remarks",
        "coarse_percent",
        "powder_percent",
        "number_of_cartons",
        "number_of_packs",
        "number_of_bundles",
        "number_of_pieces",
        "shift",
    )
    fields = {name: FlaggedValue(None) for name in field_names}
    shift = FlaggedValue("Night", 0)
    fields["shift"] = shift
    record = SimpleNamespace(**fields)

    manager = ExcelManager.__new__(ExcelManager)
    manager._get_worksheet = lambda worksheet: object()
    manager._next_row = lambda **kwargs: 12
    written_fields: dict[str, tuple[int, FlaggedValue]] = {}
    manager._write_cell = lambda ws, col, row, field: written_fields.__setitem__(
        col,
        (row, field),
    )

    getattr(manager, writer_name)(record)

    assert written_fields[expected_shift_column][1] is shift
