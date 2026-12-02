# Activity-record conversion rules

## Granulation quantities

Granulation reports may give coarse and fine-powder quantities as percentages
in the activity's `NO` value. Convert each percentage to kilograms using the
nearest preceding Sifting activity for the same batch in the same production
line and report:

```text
coarse_kg = preceding_sifting_kg * coarse_percent / 100
powder_kg = preceding_sifting_kg * fine_powder_percent / 100
```

The converter uses an explicitly labeled kilogram value when the granulation
activity supplies one directly. It does not use a Sifting quantity from another
batch. If a percentage is present but no valid preceding Sifting kilogram value
is available, the derived field is `None` with flag `2`. Values are not rounded
during conversion.

## Shift resolution from receipt time

Zoho's timezone-aware `received_at` timestamp is converted to `Africa/Lagos`
before checking the shift windows. Receipt times from 16:00 through 22:00,
inclusive, indicate Day shift; times from 04:00 through 10:00, inclusive,
indicate Night shift. If this inferred shift differs from a clear Day or Night
shift in the report, the inferred shift is used and the shift field receives
flag `3`.

Timestamps outside both windows do not change the report shift or its flag.
Missing or unclear report shifts are also left at their existing parsed value
and flag. When the resolved shift has flag `3`, every time field in the record
inherits flag `3` while retaining its parsed value.

## Writing shift values to Excel

Every converted activity record carries its resolved shift. The Excel writer
writes that value into the `SHIFT` column of the corresponding activity table.
The workbook schema currently places those columns as follows:

| Worksheet | Table | `SHIFT` column |
| --- | --- | --- |
| `BLENDING` | `Table7` | N |
| `BLISTERING` | `Table20` | M |
| `COATING` | `Table715` | L |
| `COMPRESSION` | `Table16` | L |
| `DISPENSING` | `Table5` | M |
| `FILLING` | `Table18` | O |
| `GRANULATION` | `Table13` | L |
| `OVERPRINTING` | `Table21` | P |
| `PACKAGING` | `Table17` | M |
| `SIFTING` | `Table6` | M |

Workbook validation checks that each expected `SHIFT` header is present in its
configured column before DEApp writes records. If a workbook uses a different
layout, update the writer mappings and this table together; DEApp should stop
before writing rather than place a value under an unrelated heading.

## Reference data from the workbook

DEApp reads these business lookup values from tables on the workbook's
`DATA VALIDATION` sheet before retrieving and converting Zoho reports:

| Table | Workbook columns | In-memory value |
| --- | --- | --- |
| `ProductsAndCode` | `PRODUCT CODE`, `PRODUCT` | `PRODUCTS: dict[str, str]` |
| `ProductionLine` | `LINE` | `PRODUCTION_LINES: list[str]` |
| `MachineAndLine` | `LINE`, `MACHINE` | `MACHINE_BY_LINE: dict[str, str]` |
| `PiecesPerCarton` | `PRODUCT CODE`, `PIECES PER CARTON` | `PRODUCT_PIECES_PER_CARTON: dict[str, int]` |

The product-code tables use two-digit string keys because existing conversion
rules identify products from the first two batch-number characters. Numeric
codes such as `5` are normalized to `"05"`; codes outside `0` through `99` or
codes that are not whole numbers are rejected. Product and line names are
trimmed strings. Pieces per carton must be a positive whole number and is
stored as a Python `int`.

DEApp rejects missing sheets, tables, or required headers; duplicate headers
or keys; rows with missing required values; and tables without data. Fully
blank rows inside a table are ignored. All four tables must load successfully
before the runtime lookup values are replaced. A failure stops the run before
Zoho messages are retrieved or the workbook is updated or uploaded. The
existing constant names remain available to the conversion helpers, while
the production workflow refreshes their values from the downloaded workbook
on each run.
