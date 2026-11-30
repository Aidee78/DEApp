"""Validate and update DEApp's local Excel workbook copy."""

from pathlib import Path
import logging
import zipfile

from deapp.application.exceptions import ExcelWriteError
from deapp.logging.logger import log_exception_context, log_function_call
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
logger = logging.getLogger(__name__)


@log_function_call
def validate_workbook(path: Path) -> None:
    """Check XLSX archive integrity and verify every sheet/table DEApp writes."""
    path = Path(path)
    logger.info("Workbook validation started: path=%s.", path)
    if not path.is_file():
        logger.error(
            "Workbook validation failed: local file does not exist: path=%s.",
            path,
        )
        raise ExcelWriteError("The local workbook is missing or empty.")
    size_bytes = path.stat().st_size
    logger.info("Workbook file found: path=%s size_bytes=%d.", path, size_bytes)
    if size_bytes == 0:
        logger.error(
            "Workbook validation failed: local file is empty: path=%s.", path
        )
        raise ExcelWriteError("The local workbook is missing or empty.")
    if not zipfile.is_zipfile(path):
        logger.error(
            "Workbook validation failed: file is not an XLSX archive: path=%s.",
            path,
        )
        raise ExcelWriteError("The local workbook is not a valid XLSX file.")

    try:
        with zipfile.ZipFile(path) as archive:
            members = set(archive.namelist())
            required_members = {"[Content_Types].xml", "xl/workbook.xml"}
            missing_members = sorted(required_members - members)
            if missing_members:
                logger.error(
                    "Workbook validation failed: required XLSX component(s) "
                    "are missing: components=%s.",
                    ", ".join(missing_members),
                )
                raise ExcelWriteError(
                    "The local workbook is missing required XLSX components."
                )
            logger.info(
                "XLSX archive components found: member_count=%d; "
                "checking CRC integrity.",
                len(members),
            )
            damaged_member = archive.testzip()
            if damaged_member is not None:
                logger.error(
                    "Workbook validation failed: damaged XLSX archive "
                    "component=%s.",
                    damaged_member,
                )
                raise ExcelWriteError(
                    "The local workbook contains a damaged XLSX component."
                )
    except zipfile.BadZipFile as error:
        logger.error(
            "Workbook validation failed while reading XLSX archive: error_type=%s.",
            type(error).__name__,
        )
        log_exception_context(logger, "read XLSX archive", error)
        raise ExcelWriteError(
            "The local workbook is not a valid XLSX file."
        ) from error

    stage = "open workbook in Excel"
    try:
        logger.info(
            "Opening workbook in Excel to inspect required worksheets and tables."
        )
        with ExcelManager(path) as excel:
            excel.save_progress = False
            for _, _, sheet_name, table_name in RECORD_WRITERS:
                stage = f"find worksheet {sheet_name!r}"
                logger.info(
                    "Checking workbook structure: sheet=%s table=%s.",
                    sheet_name,
                    table_name,
                )
                sheet = excel.workbook.sheets[sheet_name]
                stage = f"find table {table_name!r} on worksheet {sheet_name!r}"
                table = sheet.tables[table_name]
                shift_column = SHIFT_COLUMNS[(sheet_name, table_name)]
                stage = (
                    f"validate SHIFT header for table {table_name!r} "
                    f"on worksheet {sheet_name!r}"
                )
                shift_header = sheet.range(f"{shift_column}1")
                table_range = table.range

                if not (
                    table_range.column
                    <= shift_header.column
                    <= table_range.last_cell.column
                ) or str(shift_header.value or "").strip().casefold() != "shift":
                    logger.error(
                        "Workbook validation failed: SHIFT header mismatch: "
                        "sheet=%s table=%s cell=%s1 actual_header=%r.",
                        sheet_name,
                        table_name,
                        shift_column,
                        shift_header.value,
                    )
                    raise ExcelWriteError(
                        f"Workbook table {table_name!r} on sheet "
                        f"{sheet_name!r} must contain a SHIFT header in "
                        f"column {shift_column}. Use the updated workbook."
                    )
                logger.info(
                    "Workbook sheet and table validated: sheet=%s table=%s "
                    "shift_header_cell=%s1.",
                    sheet_name,
                    table_name,
                    shift_column,
                )
    except ExcelWriteError as error:
        logger.error(
            "Workbook validation stopped during stage=%s error=%s.",
            stage,
            error,
        )
        log_exception_context(logger, stage, error)
        raise
    except Exception as error:
        logger.error(
            "Workbook validation failed during stage=%s error_type=%s.",
            stage,
            type(error).__name__,
        )
        safe_detail = " ".join(str(error).split())[:300]
        if safe_detail:
            logger.error(
                "Workbook validation failure detail: stage=%s detail=%s.",
                stage,
                safe_detail,
            )
        log_exception_context(logger, stage, error)
        raise ExcelWriteError(
            "Excel could not verify the workbook's expected sheets and tables."
        ) from error
    logger.info("Workbook validation succeeded: path=%s.", path)


@log_function_call
def update_workbook(path: Path, records_by_type: dict[str, list[object]]) -> None:
    """Append the prepared record groups with the existing ExcelManager writers."""
    expected_types = {record_type for record_type, *_ in RECORD_WRITERS}
    if set(records_by_type) != expected_types:
        logger.error(
            "Workbook update rejected: prepared record type set is invalid: "
            "expected=%s actual=%s.",
            ", ".join(sorted(expected_types)),
            ", ".join(sorted(records_by_type)),
        )
        raise ExcelWriteError(
            "Prepared workbook records do not match the configured record types."
        )

    try:
        logger.info(
            "Opening local workbook for update: record_counts={%s}.",
            ", ".join(
                f"{record_type}={len(records)}"
                for record_type, records in records_by_type.items()
            ),
        )
        with ExcelManager(Path(path)) as excel:
            for record_type, writer_name, _, _ in RECORD_WRITERS:
                writer = getattr(excel, writer_name)
                logger.info(
                    "Writing workbook record group: record_type=%s "
                    "record_count=%d.",
                    record_type,
                    len(records_by_type[record_type]),
                )
                for record in records_by_type[record_type]:
                    writer(record)
        logger.info("Local workbook update and save completed.")
    except ExcelWriteError as error:
        logger.error(
            "Local workbook update stopped because an Excel operation failed: %s",
            error,
        )
        raise
    except Exception as error:
        logger.error(
            "Local workbook update failed: error_type=%s.", type(error).__name__
        )
        log_exception_context(logger, "update local workbook", error)
        raise ExcelWriteError("Could not update the local workbook.") from error
