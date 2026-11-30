"""Load and validate business lookup tables from the downloaded workbook."""

from dataclasses import dataclass
from pathlib import Path
import re

from deapp.application.exceptions import ExcelWriteError
from deapp.logging.logger import log_function_call
from deapp.services.excel import utils
from deapp.services.excel_writer.writer import ExcelManager


DATA_VALIDATION_SHEET = "DATA VALIDATION"


@dataclass(frozen=True, slots=True)
class ReferenceData:
    """Typed reference values used while converting reports into Excel rows."""

    production_lines: list[str]
    products: dict[str, str]
    machine_by_line: dict[str, str]
    product_pieces_per_carton: dict[str, int]


@log_function_call
def load_reference_data(path: Path) -> ReferenceData:
    """Read all four required tables and install their values for conversion.

    The utility lookups are changed only after every table has been read and
    validated. A malformed or missing table therefore stops the workflow
    without leaving partially refreshed reference data in the process.
    """
    try:
        with ExcelManager(Path(path)) as excel:
            excel.save_progress = False
            sheet = excel.workbook.sheets[DATA_VALIDATION_SHEET]

            products_rows = _read_table_rows(
                sheet,
                "ProductsAndCode",
                ("PRODUCT CODE", "PRODUCT"),
            )
            production_line_rows = _read_table_rows(
                sheet,
                "ProductionLine",
                ("LINE",),
            )
            machine_rows = _read_table_rows(
                sheet,
                "MachineAndLine",
                ("LINE", "MACHINE"),
            )
            pieces_rows = _read_table_rows(
                sheet,
                "PiecesPerCarton",
                ("PRODUCT CODE", "PIECES PER CARTON"),
            )

        reference_data = ReferenceData(
            production_lines=_production_lines(production_line_rows),
            products=_products(products_rows),
            machine_by_line=_machine_by_line(machine_rows),
            product_pieces_per_carton=_pieces_per_carton(pieces_rows),
        )
    except ExcelWriteError:
        raise
    except Exception as error:
        raise ExcelWriteError(
            "Could not read the required reference tables from the workbook."
        ) from error

    utils.configure_reference_data(
        production_lines=reference_data.production_lines,
        products=reference_data.products,
        machine_by_line=reference_data.machine_by_line,
        product_pieces_per_carton=reference_data.product_pieces_per_carton,
    )
    return reference_data


def _read_table_rows(
    sheet: object,
    table_name: str,
    required_headers: tuple[str, ...],
) -> list[dict[str, object]]:
    """Return non-empty rows keyed by normalized column header."""
    try:
        table = sheet.tables[table_name]  # type: ignore[attr-defined]
        header_values = table.header_row_range.options(ndim=1).value
        headers = _as_header_list(header_values)
        normalized_headers: list[str] = []
        for header in headers:
            if not isinstance(header, str) or not header.strip():
                raise ExcelWriteError(
                    f"Workbook table {table_name!r} contains an empty column header."
                )
            normalized_headers.append(header.strip().casefold())

        if len(set(normalized_headers)) != len(normalized_headers):
            raise ExcelWriteError(
                f"Workbook table {table_name!r} contains duplicate column headers."
            )

        missing = [
            header
            for header in required_headers
            if header.casefold() not in normalized_headers
        ]
        if missing:
            raise ExcelWriteError(
                f"Workbook table {table_name!r} is missing required column(s): "
                f"{', '.join(missing)}."
            )

        body_range = table.data_body_range
        if body_range is None:
            raw_rows: object = []
        else:
            raw_rows = body_range.options(ndim=2).value
        value_rows = _as_data_rows(raw_rows, len(headers))
    except ExcelWriteError:
        raise
    except Exception as error:
        raise ExcelWriteError(
            f"Could not read workbook table {table_name!r} from the "
            f"{DATA_VALIDATION_SHEET!r} sheet."
        ) from error

    rows: list[dict[str, object]] = []
    for row_number, values in enumerate(value_rows, start=1):
        if len(values) != len(headers):
            raise ExcelWriteError(
                f"Workbook table {table_name!r} has a malformed data row "
                f"at table row {row_number}."
            )
        if all(_is_blank(value) for value in values):
            continue
        rows.append(dict(zip(normalized_headers, values, strict=True)))

    if not rows:
        raise ExcelWriteError(
            f"Workbook table {table_name!r} on sheet "
            f"{DATA_VALIDATION_SHEET!r} contains no data rows."
        )
    return rows


def _as_header_list(value: object) -> list[object]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _as_data_rows(value: object, width: int) -> list[list[object]]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        return [[value]]
    if not value:
        return []
    if all(isinstance(row, (list, tuple)) for row in value):
        return [list(row) for row in value]
    if width == 1:
        return [[item] for item in value]
    return [list(value)]


def _is_blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _required_text(row: dict[str, object], column: str, table_name: str) -> str:
    value = row[column.casefold()]
    if not isinstance(value, str) or not value.strip():
        raise ExcelWriteError(
            f"Workbook table {table_name!r} contains a blank or non-text "
            f"value in {column!r}."
        )
    return value.strip()


def _product_code(value: object, table_name: str) -> str:
    if isinstance(value, bool):
        raise _invalid_product_code(table_name)
    if isinstance(value, int):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, str) and re.fullmatch(r"\d{1,2}", value.strip()):
        number = int(value.strip())
    else:
        raise _invalid_product_code(table_name)

    if number < 0 or number > 99:
        raise _invalid_product_code(table_name)
    return f"{number:02d}"


def _invalid_product_code(table_name: str) -> ExcelWriteError:
    return ExcelWriteError(
        f"Workbook table {table_name!r} has a product code that cannot be "
        "represented as a two-digit string."
    )


def _products(rows: list[dict[str, object]]) -> dict[str, str]:
    products: dict[str, str] = {}
    for row in rows:
        code = _product_code(row["product code"], "ProductsAndCode")
        product = _required_text(row, "PRODUCT", "ProductsAndCode")
        if code in products:
            raise ExcelWriteError(
                f"Workbook table 'ProductsAndCode' contains duplicate "
                f"product code {code!r}."
            )
        products[code] = product
    return products


def _production_lines(rows: list[dict[str, object]]) -> list[str]:
    lines: list[str] = []
    seen: set[str] = set()
    for row in rows:
        line = _required_text(row, "LINE", "ProductionLine")
        identity = line.casefold()
        if identity in seen:
            raise ExcelWriteError(
                f"Workbook table 'ProductionLine' contains duplicate line {line!r}."
            )
        seen.add(identity)
        lines.append(line)
    return lines


def _machine_by_line(rows: list[dict[str, object]]) -> dict[str, str]:
    machines: dict[str, str] = {}
    seen: set[str] = set()
    for row in rows:
        line = _required_text(row, "LINE", "MachineAndLine")
        machine = _required_text(row, "MACHINE", "MachineAndLine")
        identity = line.casefold()
        if identity in seen:
            raise ExcelWriteError(
                f"Workbook table 'MachineAndLine' contains duplicate line {line!r}."
            )
        seen.add(identity)
        machines[line] = machine
    return machines


def _pieces_per_carton(rows: list[dict[str, object]]) -> dict[str, int]:
    pieces_by_code: dict[str, int] = {}
    for row in rows:
        code = _product_code(row["product code"], "PiecesPerCarton")
        value = row["pieces per carton"]
        if isinstance(value, bool):
            raise _invalid_pieces_per_carton()
        if isinstance(value, int):
            pieces = value
        elif isinstance(value, float) and value.is_integer():
            pieces = int(value)
        elif isinstance(value, str) and re.fullmatch(r"\d+", value.strip()):
            pieces = int(value.strip())
        else:
            raise _invalid_pieces_per_carton()

        if pieces <= 0:
            raise _invalid_pieces_per_carton()
        if code in pieces_by_code:
            raise ExcelWriteError(
                f"Workbook table 'PiecesPerCarton' contains duplicate "
                f"product code {code!r}."
            )
        pieces_by_code[code] = pieces
    return pieces_by_code


def _invalid_pieces_per_carton() -> ExcelWriteError:
    return ExcelWriteError(
        "Workbook table 'PiecesPerCarton' must contain positive whole-number "
        "values in 'PIECES PER CARTON'."
    )
