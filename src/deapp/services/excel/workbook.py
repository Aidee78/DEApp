"""Validate and update DEApp's local Excel workbook copy."""

from pathlib import Path
import zipfile

from deapp.application.exceptions import ExcelWriteError
from deapp.services.excel_writer.writer import ExcelManager


RECORD_WRITERS: tuple[tuple[str, str, str, str], ...] = (
    ("blending", "write_blending_record", "BLENDING", "Table7"),
    ("blistering", "write_blistering_record", "BLISTERING", "Table20"),
    ("coating", "write_coating_record", "COATING", "Table715"),
    ("compression", "write_compression_record", "COMPRESSION", "Table16"),
    ("dispensing", "write_dispensing_record", "DISPENSING", "Table5"),
    ("filling", "write_filling_record", "FILLING", "Table18"),
    ("granulation", "write_granulation_record", "GRANULATION", "Table13"),
    ("overprinting", "write_overprinting_record", "OVERPRINTING", "Table21"),
    ("packaging", "write_packaging_record", "PACKAGING", "Table17"),
    ("sifting", "write_sifting_record", "SIFTING", "Table6"),
)

# These positions are part of the workbook schema used by the record writers.
# Each table's configured SHIFT column is checked before any records are written.
SHIFT_COLUMNS: dict[tuple[str, str], str] = {
    ("BLENDING", "Table7"): "N",
    ("BLISTERING", "Table20"): "M",
    ("COATING", "Table715"): "L",
    ("COMPRESSION", "Table16"): "L",
    ("DISPENSING", "Table5"): "M",
    ("FILLING", "Table18"): "O",
    ("GRANULATION", "Table13"): "L",
    ("OVERPRINTING", "Table21"): "P",
    ("PACKAGING", "Table17"): "M",
    ("SIFTING", "Table6"): "M",
}


def validate_workbook(path: Path) -> None:
    """Check XLSX archive integrity and verify every sheet/table DEApp writes."""
    path = Path(path)
    if not path.is_file() or path.stat().st_size == 0:
        raise ExcelWriteError("The local workbook is missing or empty.")
    if not zipfile.is_zipfile(path):
        raise ExcelWriteError("The local workbook is not a valid XLSX file.")

    try:
        with zipfile.ZipFile(path) as archive:
            members = set(archive.namelist())
            if not {"[Content_Types].xml", "xl/workbook.xml"}.issubset(members):
                raise ExcelWriteError(
                    "The local workbook is missing required XLSX components."
                )
            if archive.testzip() is not None:
                raise ExcelWriteError(
                    "The local workbook contains a damaged XLSX component."
                )
    except zipfile.BadZipFile as error:
        raise ExcelWriteError("The local workbook is not a valid XLSX file.") from error

    try:
        with ExcelManager(path) as excel:
            excel.save_progress = False
            for _, _, sheet_name, table_name in RECORD_WRITERS:
                sheet = excel.workbook.sheets[sheet_name]
                table = sheet.tables[table_name]
                shift_column = SHIFT_COLUMNS[(sheet_name, table_name)]
                shift_header = sheet.range(f"{shift_column}1")
                table_range = table.range

                if not (
                    table_range.first_cell.column
                    <= shift_header.column
                    <= table_range.last_cell.column
                ) or str(shift_header.value or "").strip().casefold() != "shift":
                    raise ExcelWriteError(
                        f"Workbook table {table_name!r} on sheet "
                        f"{sheet_name!r} must contain a SHIFT header in "
                        f"column {shift_column}. Use the updated workbook."
                    )
    except ExcelWriteError:
        raise
    except Exception as error:
        raise ExcelWriteError(
            "Excel could not verify the workbook's expected sheets and tables."
        ) from error


def update_workbook(path: Path, records_by_type: dict[str, list[object]]) -> None:
    """Append the prepared record groups with the existing ExcelManager writers."""
    expected_types = {record_type for record_type, *_ in RECORD_WRITERS}
    if set(records_by_type) != expected_types:
        raise ExcelWriteError(
            "Prepared workbook records do not match the configured record types."
        )

    try:
        with ExcelManager(Path(path)) as excel:
            for record_type, writer_name, _, _ in RECORD_WRITERS:
                writer = getattr(excel, writer_name)
                for record in records_by_type[record_type]:
                    writer(record)
    except ExcelWriteError:
        raise
    except Exception as error:
        raise ExcelWriteError("Could not update the local workbook.") from error
