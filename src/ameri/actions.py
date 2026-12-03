"""Типовые действия, которые Менеджер вызывает в Чате."""

from __future__ import annotations

import re
import sys
import tempfile
import zipfile
import xml.etree.ElementTree as ET

import httpx
import yaml
from dataclasses import dataclass, field, is_dataclass, replace
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from pathlib import Path

from . import drawing_spec
from .llm import DEEPSEEK_TIMEOUT, NO_CONNECTION_MESSAGE, DeepSeekChat, key_problem
from .materials import MAX_SECTIONS, Material, find_sections, sections_context
from .store import Attachment, Message, Usage

TEXT_SUFFIXES = {".md", ".txt", ".csv"}
PARSED_SUFFIXES = {".xlsx", ".docx", ".doc"}
DUCT_SUFFIXES = {".md", ".xlsx", ".docx", ".doc", ".csv", ".odt"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}
CONNECTION_TYPES = {"Фланец": "flange", "Раструб": "socket", "Без соединения": "none"}
# Вид спецификации при расчётке выбирает менеджер. «С чертежа» — только склейка и файл на проверку, без модели.
SPEC_LAYOUT_PLAIN = "plain"
SPEC_LAYOUT_DRAWING = "drawing"
SPEC_LAYOUTS = {"Обычная таблица": SPEC_LAYOUT_PLAIN, "Спецификация с чертежа": SPEC_LAYOUT_DRAWING}
DUCT_TEMPLATE_NAME = "шаблон расчетки стоимости воздуховодов.xlsx"
MAX_FILE_CHARS = 60_000
# Бюджет истории Чата в символах (~40–50 тыс. токенов): старые сообщения отбрасываются первыми.
MAX_HISTORY_CHARS = 150_000
PREVIEW_MAX_CHARS = 20_000
PREVIEW_MAX_ROWS = 200


@dataclass(frozen=True)
class ActionResult:
    text: str
    files: list[tuple[str, bytes]] = field(default_factory=list)
    usage: Usage | None = None


@dataclass(frozen=True)
class AttachmentPreview:
    """Предпросмотр вложения в Чате: без обращения к DeepSeek или прототипу duct-calc."""

    kind: str  # "image" | "pdf" | "markdown" | "text" | "table" | "unsupported"
    text: str = ""
    rows: list[list[str]] = field(default_factory=list)
    truncated: bool = False


def _odt_node_text(node: ET.Element) -> str:
    parts = [node.text or ""]
    for child in node:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "s":
            parts.append(" " * int(next((v for k, v in child.attrib.items() if k.endswith("}c")), "1")))
        elif tag in ("tab", "line-break"):
            parts.append(" ")
        else:
            parts.append(_odt_node_text(child))
        parts.append(child.tail or "")
    return "".join(parts)


def odt_text(path: Path) -> str:
    """Текст OpenDocument (.odt): абзац — строка, строка таблицы — ячейки через « | »."""

    root = ET.fromstring(zipfile.ZipFile(path).read("content.xml"))
    lines: list[str] = []

    def walk(node: ET.Element) -> None:
        for child in node:
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "table-row":
                cells = [
                    " ".join(_odt_node_text(cell).split())
                    for cell in child
                    if cell.tag.rsplit("}", 1)[-1] == "table-cell"
                ]
                row = " | ".join(cell for cell in cells if cell)
                if row:
                    lines.append(row)
            elif tag in ("p", "h"):
                text = " ".join(_odt_node_text(child).split())
                if text:
                    lines.append(text)
            else:
                walk(child)

    walk(root)
    return "\n".join(lines)


HEADER_WORDS = (
    "наименование", "номенклатура", "кол-во", "количество", "ед.", "ед ", "единица", "позиция", "примечание"
)
INDEX_HEADERS = ("№", "n", "no", "№ п/п", "номер", "поз.", "поз")
# Расчётные колонки (клиенты присылают заявку в копии нашей расчётки): их нули и #DIV/0! — не текст позиции.
CALC_HEADERS = (
    "s ", "площад", "цена", "плотност", "% на", "раскрой", "к/эф", "коэф", "итого", "соединени", "масса",
    "стоимост", "сумма",
)
EXCEL_ERROR = re.compile(r"#(?:DIV/0!|N/A|VALUE!|REF!|NAME\?|NUM!|NULL!)", re.IGNORECASE)


def _is_header(cells: list[str]) -> bool:
    """Шапка таблицы: несколько ячеек, ни одной с числом, хотя бы одна — «Наименование», «Кол-во», «Ед.»…

    Цифры внутри подписей бывают («S элемента, м2»), поэтому отличаем шапку от позиции по ячейке-числу.
    """

    return (
        len(cells) > 1
        and not any(re.fullmatch(r"\d+(?:[.,]\d+)?", cell) for cell in cells)
        and any(cell.lower().strip().startswith(HEADER_WORDS) or cell.strip().lower() in INDEX_HEADERS for cell in cells)
    )


UNIT_CELL = re.compile(r"(?:м|мп|м\.\s*п|п\.?\s*м|пог\.?\s*м|шт|м2|м²|кв\.?\s*м|компл|к-т|кг)\.?", re.IGNORECASE)
# Единица колонки — погонные метры (не м² и не штуки).
_METER_UNIT_RE = re.compile(r"^(?:м\.?\s*п\.?|п\.?\s*м\.?|пог\.?\s*м|мп|м)\.?$", re.IGNORECASE)
_NUMBER_CELL = re.compile(r"\d+(?:[.,]\d+)?")


def _spec_header_map(row: list[str]) -> dict[str, int]:
    """Индексы колонок по подписям шапки. Имя и количество обязательны для сборки по колонкам."""

    mapping: dict[str, int] = {}
    for index, cell in enumerate(row):
        low = cell.lower().strip()
        if not low or low in INDEX_HEADERS:
            continue
        if "наименование" in low or low.startswith("номенклатура"):
            mapping.setdefault("name", index)
        elif low.startswith("длина"):
            mapping.setdefault("length", index)
        elif low.startswith("толщина"):
            mapping.setdefault("thickness", index)
        elif "единиц" in low or low.startswith("ед"):
            mapping.setdefault("unit", index)
        elif low.startswith(("кол-во", "количество")) or "кол" in low:
            mapping.setdefault("qty", index)
    return mapping


def _cell_at(row: list[str], columns: dict[str, int], key: str) -> str:
    index = columns.get(key)
    if index is None or index >= len(row):
        return ""
    value = row[index]
    return "" if EXCEL_ERROR.fullmatch(value) else value


def _decimal_cell(text: str) -> Decimal | None:
    if not text:
        return None
    match = _NUMBER_CELL.fullmatch(text.replace(" ", ""))
    if match is None:
        return None
    return Decimal(match.group(0).replace(",", "."))


def _format_number(value: Decimal) -> str:
    if value == value.to_integral_value():
        return str(int(value))
    return format(value, "f").rstrip("0").rstrip(".")


def _with_size_suffix(name: str, length: str, thickness: str) -> str:
    if length:
        name = f"{name} L={length}"
    if thickness:
        name = f"{name} δ={thickness}"
    return name


def _lines_from_mapped_row(
    cells: list[str], columns: dict[str, int], calc_columns: set[int]
) -> list[tuple[str, str | None]] | None:
    """Собрать строки позиции по колонкам шапки; None — этой строке нужна старая склейка."""

    useful = [cell for i, cell in enumerate(cells) if cell and i not in calc_columns]
    if not useful:
        return []
    if len(useful) > 1 and all(re.fullmatch(r"\d+(?:[.,]\d+)?", cell) for cell in useful):
        return []
    if len(useful) == 1:
        return [(useful[0], None)]
    name = _cell_at(cells, columns, "name")
    qty_text = _cell_at(cells, columns, "qty")
    if not name or not qty_text:
        return None
    unit = _cell_at(cells, columns, "unit")
    length_text = _cell_at(cells, columns, "length")
    thickness_text = _cell_at(cells, columns, "thickness")
    length_mm = _decimal_cell(length_text) if length_text else None
    thickness = _format_number(_decimal_cell(thickness_text)) if _decimal_cell(thickness_text) else ""
    qty = _decimal_cell(qty_text)
    length_fmt = _format_number(length_mm) if length_mm is not None else ""
    if length_mm is not None and length_mm > 0 and qty is not None and qty > 0 and _METER_UNIT_RE.fullmatch(unit):
        total_mm = qty * Decimal(1000)
        pieces = int(total_mm // length_mm)
        remainder = total_mm % length_mm
        rows: list[tuple[str, str | None]] = []
        if pieces:
            piece_qty = str(pieces)
            text = _with_size_suffix(name, length_fmt, thickness)
            rows.append((f"{text} — {piece_qty} шт", piece_qty))
        if remainder:
            rem_fmt = _format_number(remainder)
            text = _with_size_suffix(name, rem_fmt, thickness)
            rows.append((f"{text} — 1 шт", "1"))
        return rows or None
    qty_fmt = _format_number(qty) if qty is not None else qty_text.replace(",", ".")
    text = _with_size_suffix(name, length_fmt, thickness)
    suffix = f"{qty_fmt} {unit}".strip()
    return [(f"{text} — {suffix}" if suffix else text, qty_fmt if qty is not None else None)]


def table_lines(rows: list[list[str]]) -> list[tuple[str, str | None]]:
    """Строки таблицы спецификации — (текст «Наименование — количество ед.», количество).

    Шапка и колонка с номером строки убираются: модель разбора путает их с позициями
    и с количеством. Строка из одной ячейки — заголовок раздела, количество у неё None.
    Колонки шапки с расчётом (площадь, цена, итого) и ошибки Excel в текст не попадают.
    Если шапка называет колонки «Длина» и «Кол-во», длина штуки берётся из колонки длины
    (при метрах погонаж режется на эти штуки), а не первое число после имени.
    """

    lines: list[tuple[str, str | None]] = []
    index_column = False
    calc_columns: set[int] = set()
    columns: dict[str, int] | None = None
    for raw in rows:
        cells = [" ".join(str(cell).split()) for cell in raw]
        if _is_header([cell for cell in cells if cell]):
            index_column = next(cell for cell in cells if cell).lower() in INDEX_HEADERS
            calc_columns = {i for i, cell in enumerate(cells) if cell.lower().startswith(CALC_HEADERS)}
            mapped = _spec_header_map(cells)
            columns = mapped if "name" in mapped and "qty" in mapped else None
            continue
        if columns is not None:
            mapped_lines = _lines_from_mapped_row(cells, columns, calc_columns)
            if mapped_lines is not None:
                lines.extend(mapped_lines)
                continue
        cells = [
            cell for i, cell in enumerate(cells) if cell and i not in calc_columns and not EXCEL_ERROR.fullmatch(cell)
        ]
        if not cells:
            continue
        if index_column and len(cells) > 1 and cells[0].rstrip(".").isdigit():
            cells = cells[1:]
        if len(cells) > 1 and all(re.fullmatch(r"\d+(?:[.,]\d+)?", cell) for cell in cells):
            # Строка нумерации колонок («1 | 2 | 3 | 4 | 5 | 6») — не позиция.
            continue
        if len(cells) == 1:
            lines.append((cells[0], None))
            continue
        index = next((i for i, c in enumerate(cells) if i and re.fullmatch(r"\d+(?:[.,]\d+)?", c)), None)
        quantity = cells[index].replace(",", ".") if index else None
        if index and index > 1 and UNIT_CELL.fullmatch(cells[index - 1]):
            # Прототип узнаёт метраж только как «54.8 м», не «м. 54.8».
            cells[index - 1], cells[index] = cells[index], cells[index - 1]
        lines.append((f"{cells[0]} — {' '.join(cells[1:])}", quantity))
    return lines


def _markdown_rows(text: str) -> list[list[str] | str]:
    """Строки Markdown: строка таблицы — список ячеек, остальное — текст без разметки заголовка."""

    items: list[list[str] | str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("|"):
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if all(set(cell) <= set("-: ") for cell in cells):
                continue  # разделитель |---|---|
            items.append(cells)
        elif stripped:
            items.append(stripped.lstrip("#").strip())
    return items


SYSTEM_HEADING = re.compile(r"^система\s+\S+", re.IGNORECASE)


def _xlsx_items(path: Path) -> list[list[str] | str] | None:
    """Строки листа Excel для нашего конвертера — всех .xlsx, в том числе с колонкой «№».

    Прототип при «№» и «Кол-во» дописывает «Кол-во: 6» без единицы («6 м» — отдельная ячейка),
    и модель то читает метры, то штуки: метраж не режется на 1500 + остаток. Наш конвертер
    всегда пишет «6 м; кол-во: 6» и берёт вычисленные значения формул Excel, которых прототип не видит.
    """

    import openpyxl

    try:
        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception:  # noqa: BLE001 - пусть файл читает прототип
        return None
    items: list[list[str] | str] = []
    try:
        # Считается только первая вкладка, как в прототипе: остальные — черновики и справки.
        for sheet in book.worksheets[:1]:
            for row in sheet.iter_rows(values_only=True):
                cells = ["" if value is None else str(value).strip() for value in row]
                filled = [cell for cell in cells if cell]
                if len(filled) == 1:
                    items.append(filled[0])
                elif filled:
                    items.append(cells)  # с пустыми ячейками: колонки шапки и строк должны совпасть
            items.append("")  # граница листа
    finally:
        book.close()
    return items


def spec_lines_text(path: Path) -> str | None:
    """Спецификация из .md, .odt, .csv или .xlsx без «№» — нумерованными строками для прототипа; None — не наш формат.

    С номерами («1. …») прототип делит текст на позиции сам, без модели; строки без номера
    (заголовок документа, «Система В1») в позиции не попадают. Колонку «СИСТЕМА» прототип
    берёт из строки позиции, поэтому система из заголовка раздела дописывается в каждую строку.
    """

    import csv
    import io

    suffix = path.suffix.lower()
    if suffix == ".csv":
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=";,\t") if text.strip() else csv.excel
        items: list[list[str] | str] = list(csv.reader(io.StringIO(text), dialect))
    elif suffix == ".odt":
        items = [line.split(" | ") if " | " in line else line for line in odt_text(path).splitlines()]
    elif suffix == ".md":
        items = _markdown_rows(path.read_text(encoding="utf-8", errors="replace"))
    elif suffix == ".xlsx":
        items = _xlsx_items(path)
        if items is None:
            return None
    else:
        return None

    rows: list[tuple[str, str | None]] = []
    table: list[list[str]] = []
    for item in [*items, ""]:
        if isinstance(item, list):
            table.append(item)
            continue
        rows += table_lines(table)
        table = []
        if item:
            rows.append((item, None))

    heading: list[str] = []
    lines: list[str] = []
    system = ""
    for text, quantity in rows:
        if quantity is None and " — " not in text:
            # Заголовок — строка вне таблицы или из одной ячейки. Первые — шапка документа
            # до позиций, «Система …» — раздел; остальные в позиции не попадают.
            if SYSTEM_HEADING.match(text):
                system = "система " + text.split(None, 1)[1].rstrip(".:;, ")
            elif not lines:
                heading.append(text)
            continue
        line = f"{len(lines) + 1}. {text}"
        if system:
            line += f"; {system}"  # прототип берёт метку системы до ближайшей «;»
        if quantity is not None:
            line += f"; кол-во: {quantity}"
        lines.append(line)
    return "\n".join(heading + lines)


PROBLEM_FIELDS = {
    "d_out": "второй диаметр (выход)",
    "d_dome": "диаметр купола",
    "length_mm": "длина изделия, мм",
    "branch_d": "диаметр ответвления",
}


UNCLEAR_PREFIX = "УТОЧНИТЬ"


def red_positions(xlsx: Path, limit: int = 20, kind: str = "all") -> list[str]:
    """Позиции, которые расчётка пометила «(проблема: …)», — для ответа в Чате.

    kind: «all» — все; «unclear» — только посчитанные с пометкой «УТОЧНИТЬ»; «problem» — остальные (не посчитаны).
    """

    import re

    import openpyxl

    try:
        sheet = openpyxl.load_workbook(xlsx, read_only=True).worksheets[0]
    except Exception:  # noqa: BLE001 - без списка ответ всё равно полезен
        return []
    found: list[str] = []
    for row in sheet.iter_rows(values_only=True):
        for value in row:
            if not isinstance(value, str) or "(проблема:" not in value:
                continue
            text, _, reason = value.partition("(проблема:")
            text = " ".join(text.replace("\t", " · ").split())
            text = re.sub(r"\s*·\s*Кол-во:.*$", "", text)
            reason = re.sub(r"^\s*Позиция\s*\d*:\s*", "", reason.strip().rstrip(")"))
            is_unclear = reason.startswith(UNCLEAR_PREFIX)
            if (kind == "unclear" and not is_unclear) or (kind == "problem" and is_unclear):
                break
            for field, title in PROBLEM_FIELDS.items():
                reason = reason.replace(f"размер {field}", title).replace(f"длина {field}", title).replace(field, title)
            found.append(f"«{text[:90]}» — {reason}")
            break
    if len(found) > limit:
        found = found[:limit] + [f"…и ещё {len(found) - limit}"]
    return found


FLANGE_20 = re.compile(r"фланц?\w*\s*-?\s*20\b|\bф\s*20\b|шинорейк\w*\s*20", re.IGNORECASE)


def _result_names(xlsx: Path) -> list[str]:
    """Наименования строк расчётки (колонка C под шапкой шаблона), без красных."""

    import openpyxl

    try:
        sheet = openpyxl.load_workbook(xlsx, read_only=True).worksheets[0]
    except Exception:  # noqa: BLE001 - заметки необязательны
        return []
    names = []
    for row in sheet.iter_rows(values_only=True):
        if len(row) > 2 and isinstance(row[1], int) and isinstance(row[2], str) and "(проблема:" not in row[2]:
            names.append(" ".join(row[2].replace("\t", " · ").split()))
    return names


def _umbrella_note(name: str) -> str:
    """Как посчитан зонт: вытяжной — островной по размерам из строки, остальные — с куполом по Q38."""

    lower = name.lower()
    short = name.split(" — ")[0][:90]
    if "вытяжн" in lower or "остров" in lower:
        note = "островной: низ, площадка (верх) и высота из строки"
        if "врезк" in lower:
            note += ", врезка — L200 и 1 фланец"
        return f"- «{short}» — {note}"
    return f"- «{short}» — купол взят как патрубок + 1000 мм, если не указан"


def result_notes(xlsx: Path, connection_label: str) -> list[str]:
    """Что менеджер проверяет сам после расчётки: зонты (Q38) и «фланец 20» (Q40)."""

    names = _result_names(xlsx)
    notes = []
    umbrellas = [n for n in names if "зонт" in n.lower()]
    if umbrellas:
        notes.append("Проверьте зонты вручную:\n" + "\n".join(_umbrella_note(n) for n in umbrellas))
    flanges = [n for n in names if FLANGE_20.search(n)]
    if flanges:
        where = (
            "посчитано со стандартным фланцем компании для этого сечения"
            if connection_label == "Фланец"
            else f"посчитано с выбранным соединением «{connection_label.lower()}»"
        )
        notes.append(
            f"Уточните у клиента «фланец 20» — шинорейка 20, толщина фланца 20 или полка 20? Пока {where}:\n"
            + "\n".join(f"- «{n[:90]}»" for n in flanges)
        )
    return notes


def duct_calc_available(duct_calc_dir: Path | None) -> bool:
    return bool(
        duct_calc_dir
        and (duct_calc_dir / "src" / "duct_calc").is_dir()
        and (duct_calc_dir / "data" / DUCT_TEMPLATE_NAME).is_file()
    )


def _import_duct_calc(duct_calc_dir: Path) -> None:
    src = str(duct_calc_dir / "src")
    if src not in sys.path:
        sys.path.insert(0, src)


def attachment_text(attachment: Attachment, duct_calc_dir: Path | None) -> str:
    """Текст вложения для контекста модели; для неизвестных форматов — только имя."""

    suffix = attachment.path.suffix.lower()
    text = ""
    if suffix in TEXT_SUFFIXES:
        text = attachment.path.read_text(encoding="utf-8", errors="replace")
    elif suffix == ".odt":
        try:
            text = odt_text(attachment.path)
        except (zipfile.BadZipFile, KeyError, ET.ParseError):
            text = ""
    elif suffix in PARSED_SUFFIXES and duct_calc_available(duct_calc_dir):
        _import_duct_calc(duct_calc_dir)
        from duct_calc.document_parser import parse_document

        try:
            text = parse_document(attachment.path).text
        except Exception:  # noqa: BLE001 - файл просто не попадёт в контекст
            text = ""
    if not text:
        return f"[Файл {attachment.name}: содержимое недоступно ассистенту]"
    return f"[Файл {attachment.name}]\n{text[:MAX_FILE_CHARS]}"


def _docx_text(path: Path) -> str:
    from docx import Document

    return "\n".join(p.text for p in Document(path).paragraphs)


def _xlsx_rows(path: Path) -> list[list[str]]:
    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook.worksheets[0]
        return [
            ["" if cell is None else str(cell) for cell in row]
            for row in sheet.iter_rows(max_row=PREVIEW_MAX_ROWS + 1, values_only=True)
        ]
    finally:
        workbook.close()


def attachment_preview(attachment: Attachment) -> AttachmentPreview:
    """Предпросмотр вложения в Чате, независимо от прототипа duct-calc.

    Картинки и PDF показываются как есть, .md — форматированным Markdown,
    остальные текстовые форматы и .odt — простым текстом, .xlsx — таблицей;
    для .doc (старый бинарный формат) и прочего показывается только сообщение
    о недоступности предпросмотра.
    """

    suffix = attachment.path.suffix.lower()
    try:
        if suffix in IMAGE_SUFFIXES:
            return AttachmentPreview(kind="image")
        if suffix == ".pdf":
            return AttachmentPreview(kind="pdf")
        if suffix == ".md":
            text = attachment.path.read_text(encoding="utf-8", errors="replace")
            return AttachmentPreview(kind="markdown", text=text[:PREVIEW_MAX_CHARS], truncated=len(text) > PREVIEW_MAX_CHARS)
        if suffix in TEXT_SUFFIXES:
            text = attachment.path.read_text(encoding="utf-8", errors="replace")
            return AttachmentPreview(kind="text", text=text[:PREVIEW_MAX_CHARS], truncated=len(text) > PREVIEW_MAX_CHARS)
        if suffix == ".odt":
            text = odt_text(attachment.path)
            return AttachmentPreview(kind="text", text=text[:PREVIEW_MAX_CHARS], truncated=len(text) > PREVIEW_MAX_CHARS)
        if suffix == ".docx":
            text = _docx_text(attachment.path)
            return AttachmentPreview(kind="text", text=text[:PREVIEW_MAX_CHARS], truncated=len(text) > PREVIEW_MAX_CHARS)
        if suffix == ".xlsx":
            rows = _xlsx_rows(attachment.path)
            return AttachmentPreview(kind="table", rows=rows[:PREVIEW_MAX_ROWS], truncated=len(rows) > PREVIEW_MAX_ROWS)
    except Exception:  # noqa: BLE001 - предпросмотр не должен ронять страницу
        return AttachmentPreview(kind="unsupported")
    return AttachmentPreview(kind="unsupported")


def ask_assistant(
    llm: DeepSeekChat,
    system_prompt: str,
    history: list[Message],
    duct_calc_dir: Path | None,
    names: dict[str, str],
    materials: list[Material] | None = None,
) -> ActionResult:
    """Свободный вопрос: переписка Чата с текстом вложений в пределах бюджета.

    Системный промпт (Харнес) идёт первым и одинаков для всех Чатов — это
    кэшируемый префикс DeepSeek; переписка добавляется после него. Разделы Материалов
    отрасли, подходящие к двум последним вопросам (и к файлам последнего сообщения),
    дописываются в конец последнего сообщения пользователя: так они не сдвигают
    кэшируемое начало запроса.
    """

    turns: list[dict[str, str]] = []
    files_text = ""  # вложения последнего сообщения пользователя — для подбора Материалов
    for message in history:
        content = message.content
        if message.role == "user":
            content = f"{names.get(message.author, message.author)}: {content}"
        elif message.author != "assistant":
            content = f"[Ответ исправлен руководителем {names.get(message.author, message.author)}]\n{content}"
        attached = [attachment_text(attachment, duct_calc_dir) for attachment in message.attachments]
        for text in attached:
            content += "\n\n" + text
        if message.role == "user":
            files_text = "\n".join(attached)
        turns.append({"role": message.role, "content": content})

    kept: list[dict[str, str]] = []
    budget = MAX_HISTORY_CHARS
    for turn in reversed(turns):
        budget -= len(turn["content"])
        if budget < 0 and kept:
            break
        kept.append(turn)
    kept.reverse()
    if len(kept) < len(turns):
        kept.insert(0, {"role": "user", "content": f"[Ранние сообщения чата ({len(turns) - len(kept)}) опущены из-за длины.]"})

    questions = [m.content for m in history if m.role == "user"][-2:]
    sections = find_sections(materials or [], "\n".join(questions))
    if files_text and len(sections) < MAX_SECTIONS:
        # Сначала — разделы по самому вопросу, остальные места — по тексту приложенного файла.
        extra = [s for s in find_sections(materials or [], files_text) if s not in sections]
        sections += extra[: MAX_SECTIONS - len(sections)]
    if sections:
        reference = sections_context(sections)
        if kept and kept[-1]["role"] == "user":
            kept[-1] = {"role": "user", "content": kept[-1]["content"] + "\n\n" + reference}
        else:
            kept.append({"role": "user", "content": reference})

    text, usage = llm.complete([{"role": "system", "content": system_prompt}, *kept])
    return ActionResult(text=text, usage=usage)


def duct_parse_rules(harness_dir: Path | None) -> str:
    """Правила разбора из Харнеса, которые дописываются к промпту прототипа."""

    if harness_dir is None:
        return ""
    path = harness_dir / "duct_calc" / "parse_rules.md"
    return path.read_text(encoding="utf-8").strip() if path.is_file() else ""


def duct_params(harness_dir: Path | None) -> dict:
    if harness_dir is None:
        return {}
    path = harness_dir / "duct_calc" / "params.yaml"
    return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.is_file() else {}


_KEYWORD_LISTS = {
    "passthrough_keywords": "PASSTHROUGH_ITEM_KEYWORDS",
    "grid_keywords": "GRID_KEYWORDS",
    "valve_keywords": "VALVE_KEYWORDS",
}

# Название изделия — текст до первого размера. «Муфта … М-355» — само изделие.
# «муфтовое» в хвосте отвода или воздуховода — тип соединения, не отдельная муфта.
_ITEM_HEAD_RE = re.compile(r"^\s*(?:\d+[.)]\s*)?([^\d]*)")
_COUPLING_START_RE = re.compile(r"муфт(?!ов)", re.IGNORECASE)
_COUPLING_RE = re.compile(r"(^|[\s,(])муфт(?!ов)", re.IGNORECASE)
_OTHER_PRODUCT_RE = re.compile(
    r"воздуховод|прямик|отвод|тройник|переход|зонт|колено|заглуш|шибер|клапан|реш[её]т|врезк|утк|дефлектор|шумоглуш",
    re.IGNORECASE,
)


def item_name(source_text: str) -> str:
    """Название изделия из строки таблицы: без имени листа Excel, номера и количества.

    Прототип пишет строку .xlsx как «Лист1\\t№\\tНазвание\\t…\\tКол-во», строку таблицы
    Word — «№\\tНазвание\\t…». Название ищется в начале строки, до первой цифры, поэтому
    с именем листа впереди шибер или фланец не узнаётся. Строка без табуляции не меняется.
    """

    text = source_text or ""
    if "\t" not in text:
        return text
    fields = [field.strip() for field in text.split("\t")]
    names = [field for field in fields if _is_nomenclature_field(field)]
    if not names:
        return text
    sheet_first = len(names) > 1 and names[0] == fields[0] and (
        _DEFAULT_SHEET_RE.fullmatch(fields[0]) or not fields[1] or fields[1].isdigit()
    )
    return names[1] if sheet_first else names[0]


def item_head(source_text: str) -> str:
    """Начало названия изделия до первого размера, в нижнем регистре."""

    match = _ITEM_HEAD_RE.match(_plain_item_text(item_name(source_text)))
    return (match.group(1) if match else "").lower()


def flanged_special_kind(source_text: str) -> str | None:
    """Шибер, обратный клапан и врезка — фланцы у них при любом типе соединения файла.

    Дополнения заказчика к расчёту, пункты 5.1–5.3: шибер — 4 фланца, обратный клапан
    и врезка — по 2. Узнаём по названию, как прототип: «Зонт … врезка ф315» — не врезка.
    """

    head = item_head(source_text)
    if "шибер" in head:
        return "gate"
    if "обратн" in head and "клапан" in head:
        return "reverse_valve"
    if "врезк" in head:
        return "tap"
    return None


def _with_source_text(position, text: str):
    if not is_dataclass(position) or getattr(position, "source_text", None) == text:
        return position
    return replace(position, source_text=text)


def is_coupling_item(source_text: str) -> bool:
    """Строка сама называется муфтой: одно раструбное соединение, как ниппель.

    «Муфта … для воздуховодов» остаётся муфтой. «Воздуховод … муфтовое» — нет:
    там муфта только тип соединения другого изделия.
    """

    head = _ITEM_HEAD_RE.match(item_name(source_text))
    text = (head.group(1) if head else "").replace("ё", "е").strip()
    if _COUPLING_START_RE.match(text):
        return True
    if _OTHER_PRODUCT_RE.search(text):
        return False
    return _COUPLING_RE.search(text) is not None


def names_socket_connection(source_text: str) -> bool:
    """«Муфта» и «муфтовое соединение» — то же, что раструб."""

    return "муфт" in (source_text or "").lower().replace("ё", "е")


# «Без соединения» и близкие формулировки на самой позиции. Код «_/_» — то же у СМП.
_NO_CONNECTION_RE = re.compile(
    r"без\s+соединен"
    r"|без\s+соединител"
    r"|соединен\w*\s+отсутств"
    r"|соединен\w*\s+не\s+(?:требуется|предусмотр)"
    r"|без\s+фланц\w*(?:\s+и\s+|\s*/\s*)без\s+раструб"
    r"|без\s+раструб\w*(?:\s+и\s+|\s*/\s*)без\s+фланц"
    r"|_/_",
    re.IGNORECASE,
)


def names_no_connection(source_text: str) -> bool:
    """Позиция сама помечена как изделие без фланца и без раструба."""

    return _NO_CONNECTION_RE.search((source_text or "").replace("ё", "е")) is not None


def _plain_item_text(source_text: str) -> str:
    return (source_text or "").replace("ё", "е").replace("\u00a0", " ").replace("\u202f", " ")


# «ХИМВЕНТ» само по себе — без формулы. Рядом с названием элемента строка считается.
_HIMVENT_DUCT_RE = re.compile(
    r"воздуховод|прям\w*\s+участ|прямик|отвод|колен|переход|тройник|заглуш|утк|зонт|дефлектор"
    r"|шибер|заслонк|клапан|дроссел|врезк|решетк|сетк|шумоглуш|глушител|ниппел|муфт|фланец|фланц|раструб",
    re.IGNORECASE,
)
_LONE_CONNECTION_FILLER = frozenset(
    {
        "пп",
        "полипропилен",
        "полипропиленовый",
        "полипропиленовая",
        "полипропиленовое",
        "круглый",
        "круглая",
        "круглое",
        "прямоугольный",
        "прямоугольная",
        "прямоугольное",
        "плоский",
        "плоская",
        "плоское",
        "из",
        "d",
        "ф",
        "д",
    }
)
_FLANGE_WORDS = frozenset({"фланец", "фланцы"})
_SOCKET_WORDS = frozenset({"раструб", "раструбы"})
# «фланец 20» и «ф20» — не диаметр 20 мм. «фланец 200» сюда не попадает.
_FLANGE_20_RE = re.compile(
    r"(?:фланец|фланц\w*)(?:\s*|-)?20(?!\d)|\bф\s*20(?!\d)",
    re.IGNORECASE,
)
_PIECE_QTY_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*шт\.?", re.IGNORECASE)
_LONE_RECT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*[xх×]\s*(\d+(?:[.,]\d+)?)", re.IGNORECASE)
_LONE_MARKED_ROUND_RE = re.compile(r"(?:д|ø|⌀|∅)\s*(\d+(?:[.,]\d+)?)", re.IGNORECASE)
_SYSTEM_MARK_RE = re.compile(r"\bсистема\s+([^,\n;]+)", re.IGNORECASE)
# Прототип duct-calc для .xlsx пишет «ИмяЛиста\\tстрока». Заметка нарезки метража — суффикс после « — ».
_SYSTEM_TAIL_RE = re.compile(r";\s*система\s+[^;\n]+", re.IGNORECASE)
_SEGMENT_NOTE_RE = re.compile(r"\s+—\s+(?:отрезки по |остаток ).*$", re.IGNORECASE)
# Хвост, который дописывает spec_lines_text: количество и так в своей колонке.
_QTY_TAIL_RE = re.compile(r";\s*кол-во:\s*\d+(?:[.,]\d+)?(?=\s*(?:;|$))", re.IGNORECASE)


def is_himvent_duct(source_text: str) -> bool:
    """«ХИМВЕНТ» в строке, где назван считаемый элемент воздуховода.

    Голый код «ХИМВЕНТ-…» и вентилятор с этой маркой сюда не входят.
    """

    text = _plain_item_text(source_text).lower()
    return "химвент" in text and _HIMVENT_DUCT_RE.search(text) is not None


def lone_connection_kind(source_text: str) -> str | None:
    """Строка сама называется фланцем или раструбом и задаёт размер.

    «Отвод … фланец» — изделие с соединением на хвосте. «фланец 20» — не диаметр.
    Развернутое описание со словом «для» («Фланец для прямоугольного воздуховода
    из полипропилена 200х200 мм, толщина …») — тоже отдельный фланец.
    """

    text = _plain_item_text(item_name(source_text))
    if _FLANGE_20_RE.search(text):
        return None
    head_match = _ITEM_HEAD_RE.match(text)
    head = (head_match.group(1) if head_match else "").lower().replace("ё", "е")
    words = re.findall(r"[a-zа-я]+", head)
    core = [word for word in words if word not in _LONE_CONNECTION_FILLER]
    if len(core) == 1 and core[0] in _FLANGE_WORDS:
        return "flange"
    if len(core) == 1 and core[0] in _SOCKET_WORDS:
        return "socket"
    if words and "для" in words:
        if words[0] in _FLANGE_WORDS:
            return "flange"
        if words[0] in _SOCKET_WORDS:
            return "socket"
    return None


def stated_piece_quantity(qty: object, source_text: str) -> float:
    """Количество штук из поля позиции, иначе из «N шт» в строке, иначе 1."""

    if isinstance(qty, str):
        text = qty.strip().replace(",", ".")
        if re.fullmatch(r"\d+(?:\.\d+)?", text):
            qty = float(text)
    if isinstance(qty, (int, float)) and not isinstance(qty, bool) and qty >= 1:
        return float(qty)
    piece = _PIECE_QTY_RE.search(_plain_item_text(source_text))
    if piece is not None:
        return float(piece.group(1).replace(",", "."))
    return 1.0


def lone_connection_section(source_text: str) -> tuple[str, tuple[float, ...]] | None:
    """Сечение отдельного фланца или раструба: прямоугольник либо одно число-диаметр.

    Число перед «шт» — количество, не диаметр.
    """

    text = _plain_item_text(item_name(source_text))
    rect = _LONE_RECT_RE.search(text)
    if rect is not None:
        return (
            "rect",
            (float(rect.group(1).replace(",", ".")), float(rect.group(2).replace(",", "."))),
        )
    marked = _LONE_MARKED_ROUND_RE.search(text)
    if marked is not None:
        return ("round", (float(marked.group(1).replace(",", ".")),))
    piece = _PIECE_QTY_RE.search(text)
    qty_span = piece.span(1) if piece is not None else None
    numbers: list[float] = []
    for match in re.finditer(r"\d+(?:[.,]\d+)?", text):
        if qty_span is not None and match.span() == qty_span:
            continue
        numbers.append(float(match.group(0).replace(",", ".")))
    if len(numbers) == 1:
        return ("round", (numbers[0],))
    return None


def _system_label_from_text(text: str) -> str | None:
    match = _SYSTEM_MARK_RE.search(text or "")
    if match is None:
        return None
    label = re.sub(r"\s+", " ", match.group(1)).strip(" .,:;")
    return label or None


def _is_qty_or_unit_field(field: str) -> bool:
    text = field.strip()
    return bool(re.fullmatch(r"\d+(?:[.,]\d+)?", text) or UNIT_CELL.fullmatch(text))


def _is_header_field(field: str) -> bool:
    low = field.lower().strip()
    return low in INDEX_HEADERS or any(low.startswith(word) for word in HEADER_WORDS + CALC_HEADERS)


def _is_nomenclature_field(field: str) -> bool:
    """Ячейка названия изделия: есть буквы, это не шапка, не «8» и не «шт»."""

    text = field.strip()
    if not text or _is_qty_or_unit_field(text) or _is_header_field(text) or EXCEL_ERROR.fullmatch(text):
        return False
    return bool(re.search(r"[а-яa-z]", text, re.IGNORECASE))


_SOURCE_FILENAME_RE = re.compile(
    r"(?i)(?:^|[/\\])[^/\\]+\.(?:xlsx|xls|xlsm|csv|odt|docx|doc|md)$"
)
_DEFAULT_SHEET_RE = re.compile(r"(?i)^(?:лист|sheet)\s*\d+$")


def _is_sheet_or_source_filename(label: str | None) -> bool:
    """Имя листа Excel и имя исходного файла — не обозначение системы."""

    text = (label or "").strip()
    if not text:
        return False
    return bool(_DEFAULT_SHEET_RE.fullmatch(text) or _SOURCE_FILENAME_RE.search(text))


def _allowed_system(label: str | None) -> str | None:
    text = (label or "").strip()
    if not text or _is_sheet_or_source_filename(text):
        return None
    return text


def split_system_nomenclature(text: str, existing: str | None = None) -> tuple[str | None, str]:
    """Настоящая система — в столбец «Система»; из номенклатуры её убрать.

    Имя листа Excel и имя исходного файла системой не бывают: из номенклатуры
    их тоже убираем, в колонку «Система» не пишем. В выгрузке прототипа имя
    листа — первое поле до табуляции. Метка «; система В1» из заголовка раздела
    остаётся обозначением системы.
    """

    raw = _plain_item_text(text).strip()
    # Прототип читает систему до «;», и у отрезка без «; кол-во» в неё попадает « — отрезки по …».
    existing = _SEGMENT_NOTE_RE.sub("", existing) if existing else existing
    if not raw:
        return (_allowed_system(existing), raw)
    system = _allowed_system(existing)
    note_match = _SEGMENT_NOTE_RE.search(raw)
    note = note_match.group(0) if note_match else ""
    body = raw[: note_match.start()].rstrip() if note_match else raw
    if "\t" in body:
        fields = body.split("\t")
        prefix = fields[0].strip()
        name = next((field.strip() for field in fields[1:] if _is_nomenclature_field(field)), "")
        if name and prefix and prefix.casefold() != name.casefold():
            # Первое поле выгрузки xlsx — имя листа, не система.
            if system and system.casefold() == prefix.casefold():
                system = None
        elif prefix and not name:
            name = prefix
        name = name or body
    else:
        if not system:
            system = _allowed_system(_system_label_from_text(body))
        name = _QTY_TAIL_RE.sub("", _SYSTEM_TAIL_RE.sub("", body)).strip(" ;") or body
    if note and note.strip() not in name:
        name = name.rstrip() + note
    return _allowed_system(system), _excel_plain_text(name)


def _excel_plain_text(name: str) -> str:
    """Текст, который Excel не примет за формулу: иначе книга не открывается."""

    if name[:1] in "=+-@":
        return "'" + name
    return name


def with_system_column(row):
    """Систему из номенклатуры — в поле system; имя листа и файла туда не ставить."""

    nomenclature = getattr(row, "nomenclature", None)
    if not isinstance(nomenclature, str):
        return row
    system, name = split_system_nomenclature(nomenclature, getattr(row, "system", None))
    if system == getattr(row, "system", None) and name == nomenclature:
        return row
    if is_dataclass(row) and not isinstance(row, type):
        return replace(row, system=system, nomenclature=name)
    return row


def connection_unit_cost(kind: str, shape: str, dimensions: tuple[float, ...]):
    """Цена одного соединения. Считает прототип, свою цену сюда не пишем."""

    from duct_calc.flanges import ConnectionEnd, connection_cost

    if shape == "round":
        end = ConnectionEnd.round(dimensions[0], kind)
    else:
        end = ConnectionEnd.rect(dimensions[0], dimensions[1], kind)
    return connection_cost((end,))


def _output_row(**kwargs):
    from duct_calc.xlsx_out import OutputRow

    return OutputRow(**kwargs)


def lone_connection_output_row(position, kind: str, section: tuple[str, tuple[float, ...]], *, system: str | None):
    """Строка расчётки: площади тела нет, в соединении — цена одного фланца или раструба."""

    shape, dimensions = section
    text = getattr(position, "source_text", "") or ""
    row_system, name = split_system_nomenclature(
        text, system if system is not None else _system_label_from_text(text)
    )
    source_no = getattr(position, "source_no", "")
    return _output_row(
        system=row_system,
        nomenclature=name.strip() or f"Позиция {source_no}",
        length_mm=None,
        quantity=stated_piece_quantity(getattr(position, "qty", None), text),
        thickness_mm=None,
        area_m2=None,
        l=None,
        m=None,
        connection_cost=connection_unit_cost(kind, shape, dimensions),
        # Флаг гасит тело изделия (толщина, площадь, L и M). Цена соединения
        # пишется в колонку P и входит в итог строки (N+P).
        purchased=True,
    )


def as_lone_connection(position):
    """Снять вопросы о типе и записать количество, чтобы файл с одним фланцем собрался."""

    text = getattr(position, "source_text", "") or ""
    if lone_connection_kind(text) is None:
        return position
    section = lone_connection_section(text)
    if section is None or not is_dataclass(position):
        return position
    shape, dimensions = section
    size = {"d": dimensions[0]} if shape == "round" else {"a": dimensions[0], "b": dimensions[1]}
    return replace(
        position,
        element_type=None,
        size=size,
        length_mm=None,
        ends=(),
        questions=(),
        qty=stated_piece_quantity(getattr(position, "qty", None), text),
    )


def _install_coupling_as_socket(pipeline) -> None:
    """Муфта — один раструб. «Без соединения» на строке гасит и фланец, и раструб.

    Прототип на сервере не меняется: слова ищутся здесь. Выбор в окне чата
    не перекрывает пометку на конкретной позиции.
    """

    if hasattr(pipeline, "_is_nipple_text"):
        original = getattr(pipeline, "_ameri_original_is_nipple_text", None) or pipeline._is_nipple_text
        pipeline._ameri_original_is_nipple_text = original

        def _is_nipple_text(source_text: str) -> bool:
            return original(source_text) or is_coupling_item(source_text)

        pipeline._is_nipple_text = _is_nipple_text

    if hasattr(pipeline, "with_global_connection"):
        original_global = (
            getattr(pipeline, "_ameri_original_global_connection", None) or pipeline.with_global_connection
        )
        pipeline._ameri_original_global_connection = original_global

        def with_global_connection(position, connection_type):
            text = getattr(position, "source_text", "") or ""
            if names_no_connection(text):
                connection_type = "none"
            elif names_socket_connection(text):
                connection_type = "socket"
            return original_global(position, connection_type)

        pipeline.with_global_connection = with_global_connection

    if hasattr(pipeline, "position_to_output_row"):
        original_row = (
            getattr(pipeline, "_ameri_original_position_to_output_row", None) or pipeline.position_to_output_row
        )
        pipeline._ameri_original_position_to_output_row = original_row

        def position_to_output_row(position, coefficients, *args, system=None, connection_type=None, **kwargs):
            text = getattr(position, "source_text", "") or ""
            kind = lone_connection_kind(text)
            if kind is not None:
                section = lone_connection_section(text)
                if section is not None:
                    # Тип соединения берётся из строки. Выбор на весь файл эту строку не перебивает.
                    return lone_connection_output_row(position, kind, section, system=system)
            if flanged_special_kind(text) is not None:
                # Фланцы шибера, обратного клапана и врезки — часть изделия: ни выбор на весь
                # файл, ни «без соединения» в строке их не снимают.
                connection_type = "flange"
                position = _with_source_text(position, item_name(text))
            elif names_no_connection(text):
                connection_type = "none"
            return with_system_column(
                original_row(
                    position, coefficients, *args, system=system, connection_type=connection_type, **kwargs
                )
            )

        pipeline.position_to_output_row = position_to_output_row


# --- Решения руководителя, которых ещё нет в коде прототипа (docs/decisions.md) ---
# Подключаются обёрткой, как правила Харнеса: прототип на сервере не меняется. Если такое же
# исправление появится в самом прототипе, обёртки ничего не изменят: купол уже задан, заголовков нет.

# Признаки размера в тексте: число из 3+ цифр, «45х45», «⌀90», «ф90», «d90», «δ=3».
_SIZE_IN_TEXT = re.compile(r"\d{3,}|\d+\s*[хxX×*]\s*\d+|[⌀∅Øøфd]\s*\d+|[δб]\s*=\s*\d", re.IGNORECASE)
# Количество в тексте строки: «2 шт», «10 мп», «кол-во: 4».
_QTY_IN_TEXT = re.compile(r"\d\s*(?:шт|м\.?п|мп|м\b|м2|м²)|кол-?во\s*[:=]?\s*\d", re.IGNORECASE)


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def umbrella_with_dome(position):
    """Q38: одно число у круглого зонта — патрубок; купол = патрубок + 2 × 500 (вылет), если не указан."""

    from dataclasses import replace

    if position.element_type != "umbrella_round":
        return position
    size = dict(position.size)
    if not _number(size.get("d_neck")) and _number(size.get("d")):
        size["d_neck"] = float(size["d"])
    if not _number(size.get("d_neck")) or _number(size.get("d_dome")):
        return replace(position, size=size)
    size["d_dome"] = float(size["d_neck"]) + 1000
    questions = tuple(
        q
        for q in position.questions
        if not (
            any(key in q.code.lower() for key in ("neck", "dome"))
            or any(word in q.text.lower() for word in ("патруб", "купол", "d_dome", "d_neck"))
        )
    )
    return replace(position, size=size, questions=questions)


def is_section_heading(text: str, position) -> bool:
    """Q39: строка без количества, типа и размеров («Вытяжка из химлаборатории», шапка таблицы).

    Строка с размерами, но без количества заголовком не считается: это пропуск в заявке,
    она остаётся красной «отсутствует количество».
    """

    if position.qty is not None or position.element_type is not None or position.length_mm is not None:
        return False
    if any(_number(value) for value in position.size.values()):
        return False
    return not _SIZE_IN_TEXT.search(text) and not _QTY_IN_TEXT.search(text)


def preview_without_headings(preview, compare_completeness):
    """Убрать заголовки из разбора прототипа и заново сверить полноту (сколько позиций и количеств)."""

    from dataclasses import replace
    from types import SimpleNamespace

    # Строки, которые модель не вернула («строка не разобрана»), остаются красными: это может быть позиция.
    headings = [
        item
        for item in preview.positions
        if getattr(item, "position", None) is not None and is_section_heading(item.source_text, item.position)
    ]
    if not headings:
        return preview
    heading_nos = {str(item.source_no) for item in headings}
    positions = tuple(item for item in preview.positions if str(item.source_no) not in heading_nos)
    response = replace(
        preview.response,
        positions=tuple(p for p in preview.response.positions if str(p.source_no) not in heading_nos),
    )
    old = preview.completeness
    # Заголовок, который модель вернула как позицию, входил и в число позиций источника.
    returned = sum(1 for p in preview.response.positions if str(p.source_no) in heading_nos)
    source = SimpleNamespace(
        position_count=max(old.source_position_count - returned, 0),
        quantity_sum=old.source_quantity_sum,
    )
    completeness = compare_completeness(source, response)
    warnings = tuple(w for w in preview.warnings if w != old.message)
    if completeness.message:
        warnings += (completeness.message,)
    return replace(
        preview,
        positions=positions,
        response=response,
        completeness=completeness,
        source_position_count=completeness.source_position_count,
        model_position_count=completeness.model_position_count,
        model_quantity_sum=completeness.model_quantity_sum,
        completeness_message=completeness.message,
        warnings=warnings,
    )


def without_model_warnings(preview):
    """Убрать из предупреждений свободный текст модели разбора («element_type = null…»).

    Модель описывает свой промежуточный шаг, а не результат: особые изделия и толщины дальше считает код.
    Предупреждения кода (полнота разбора, нарезка на части) остаются.
    """

    from dataclasses import replace

    model = set(preview.response.warnings)
    if not model:
        return preview
    return replace(preview, warnings=tuple(w for w in preview.warnings if w not in model))


_COEFFICIENT_NOTE = re.compile(r"Коэффициент ([LM]) для (.+) взят из скилла")


def manager_warning(text: str) -> str:
    """Предупреждение прототипа — словами менеджера; остальные без изменений."""

    match = _COEFFICIENT_NOTE.fullmatch(text)
    if match is None:
        return text
    letter, category = match.groups()
    if (letter, category) == ("L", "нестандарт фасон"):
        return "Раскрой нестандартных изделий (зонты, клапаны, шумоглушители) — 1,5 (в шаблоне «от 1,5, уточнять»)."
    what = "Раскрой" if letter == "L" else "Коэффициент на работу"
    return f"{what} для «{category}» взят по умолчанию: в шаблоне расчётки вместо числа текст."


def _install_catalog_line_rules(pipeline) -> None:
    """ХИМВЕНТ на элементе считается. Отдельный фланец или раструб не остаётся красной строкой.
    Шибер, клапан и врезка из Excel узнаются по названию, а не по имени листа.

    Прототип на сервере не меняется. Если он уже умеет то же самое, повтор ничего не добавляет:
    покупное слово снимается один раз, строка соединения пишется один раз.
    """

    if hasattr(pipeline, "_is_scrubber_text"):
        original_scrubber = (
            getattr(pipeline, "_ameri_original_is_scrubber_text", None) or pipeline._is_scrubber_text
        )
        pipeline._ameri_original_is_scrubber_text = original_scrubber

        def _is_scrubber_text(source_text: str) -> bool:
            if is_himvent_duct(source_text):
                lower = _plain_item_text(source_text).lower()
                keywords = tuple(
                    word for word in getattr(pipeline, "PASSTHROUGH_ITEM_KEYWORDS", ()) if word != "химвент"
                )
                return any(keyword in lower for keyword in keywords)
            return original_scrubber(source_text)

        pipeline._is_scrubber_text = _is_scrubber_text

    if hasattr(pipeline, "with_special_catalog_rules"):
        original_rules = (
            getattr(pipeline, "_ameri_original_special_catalog", None) or pipeline.with_special_catalog_rules
        )
        pipeline._ameri_original_special_catalog = original_rules

        def with_special_catalog_rules(position):
            text = getattr(position, "source_text", "") or ""
            if flanged_special_kind(text) is not None:
                # Сечение — из названия, а не из имени листа и количества.
                ready = original_rules(_with_source_text(position, item_name(text)))
                return _with_source_text(ready, text)
            return original_rules(as_lone_connection(position))

        pipeline.with_special_catalog_rules = with_special_catalog_rules

    if hasattr(pipeline, "_item_head"):
        original_head = getattr(pipeline, "_ameri_original_item_head", None) or pipeline._item_head
        pipeline._ameri_original_item_head = original_head
        pipeline._item_head = lambda source_text: original_head(item_name(source_text))


ROUND_FLANGE_PRICE_STEP = Decimal(25)


def ceil_to_25(price):
    """Цена вверх до ближайшего кратного 25 ₽ (круглые фланцы, решение заказчика 2026-11-12, Q56)."""

    if price is None:
        return None
    price = Decimal(str(price))
    return (price / ROUND_FLANGE_PRICE_STEP).to_integral_value(rounding=ROUND_CEILING) * ROUND_FLANGE_PRICE_STEP


def round_flange_price(d_mm, thickness_mm, material_price) -> Decimal | None:
    """Цена одного круглого фланца не из прайса: с листа 4,5 м², по диаметру фланца (+159 мм — полка и отход).

    С диаметром фланца формула повторяет число фланцев с листа из прайса шаблона (⌀110–650).
    Цена одного фланца — вверх до кратного 25 ₽. None — если с листа не выходит ни одного фланца.
    """

    sheet_price = Decimal(str(thickness_mm)) * Decimal("4.5") * Decimal("0.92") * Decimal(str(material_price))
    per_sheet = (Decimal(7_000_000) / (Decimal(str(d_mm)) + 159) ** 2).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    if per_sheet == 0:
        return None
    return ceil_to_25(sheet_price / per_sheet * Decimal("1.6"))


def round_flange_sheet_thickness(d_mm) -> Decimal:
    """Толщина листа для круглого фланца не из прайса — как в прайсе шаблона (лист «фланцы»).

    Там ⌀110–740 — 6 мм, ⌀800–1270 — 8 мм; таблица толщин прототипа (8/10/12 мм) сделала бы
    фланец дороже соседних размеров из прайса.
    """

    return Decimal(6) if Decimal(str(d_mm)) < 800 else Decimal(8)


def template_material_price(template: Path) -> Decimal | None:
    """Цена материала за кг из шаблона расчётки — та же ячейка, что прототип пишет в колонку J."""

    if not template.is_file():
        return None
    from openpyxl import load_workbook
    from duct_calc.xlsx_out import MATERIAL_PRICE_CELL, SHEET_NAME

    try:
        workbook = load_workbook(template, read_only=True, data_only=True)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        return None
    try:
        if SHEET_NAME not in workbook.sheetnames:
            return None
        value = workbook[SHEET_NAME][MATERIAL_PRICE_CELL].value
    finally:
        workbook.close()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return Decimal(str(value))


def _install_flange_price(material_price: Decimal) -> None:
    """Решения руководителя по фланцам, остальное считает прототип.

    Круглый фланец не из прайса — по цене листа, толщиной как в прайсе шаблона. Прямоугольный — по таблице
    толщин фланцев; фланцы 401–449 мм — 6 мм, как до 400: в таблице прототипа этих размеров нет.
    Толщина стенки из спецификации или от модели на фланец не переносится.
    Круглый фланец — и из прайса, и по формуле — стоит кратно 25 ₽ за штуку, пара вдвое дороже.
    """

    from duct_calc import flanges, thickness

    wall = getattr(thickness, "_ameri_original_flange_wall", None) or thickness.FLANGE_WALL
    thickness._ameri_original_flange_wall = wall
    # Границы включительные, из совпавших строк берётся большая толщина: ровно 450 мм остаётся 8 мм.
    thickness.FLANGE_WALL = (replace(wall[0], end=Decimal(450)), *wall[1:])

    original = getattr(flanges, "_ameri_original_pair_price", None) or flanges.FlangePriceBook.pair_price
    flanges._ameri_original_pair_price = original

    def pair_price(self, end, *, explicit_flange_thickness_mm=None):
        if end.kind != "round":
            return original(self, end)
        d = end.dimensions[0]
        one = None if d in self.round_prices else round_flange_price(d, round_flange_sheet_thickness(d), material_price)
        if one is None:
            pair = original(self, end)
            return replace(pair, price=ceil_to_25(pair.price / 2) * 2)
        return flanges.PairPrice(one * 2, "calculated", f"{d.normalize():f}")

    flanges.FlangePriceBook.pair_price = pair_price


def _install_decisions(pipeline) -> None:
    """Q38 и Q39 поверх прототипа: оборачиваем его функции, исходные сохраняем для повторной установки.

    Q37 (1500 + остаток) делает сам прототип; метраж больше 1500 и до 2000 мм включительно
    перехватывает `_install_short_meters_as_one_piece` (одна штука, нестандарт).
    """

    neck = getattr(pipeline, "_ameri_original_umbrella_neck", None) or pipeline.with_umbrella_optional_neck_key
    pipeline._ameri_original_umbrella_neck = neck
    pipeline.with_umbrella_optional_neck_key = lambda position: umbrella_with_dome(neck(position))

    preview = getattr(pipeline, "_ameri_original_preview", None) or pipeline.preview_specification
    pipeline._ameri_original_preview = preview
    pipeline.preview_specification = lambda **kwargs: without_model_warnings(
        preview_without_headings(preview(**kwargs), pipeline.compare_completeness)
    )


_LINE_NO_RE = re.compile(r"^\s*\d+[.)]\s*")
_DROPPED_SYSTEM_RE = re.compile(r";\s*система\s", re.IGNORECASE)
_CHUNK_BLOCK_RE = re.compile(r"^source_no=(\S+); source=[^\n]*\n(.*?)(?=\n\nsource_no=|\Z)", re.MULTILINE | re.DOTALL)


def restored_source_text(model_text: str, source_line: str) -> str | None:
    """Исходная строка вместо обрезка от модели, если модель отбросила хвост с «; система …».

    Модель обрезает и перед количеством («— 1 шт.; система …»): тогда возвращается и оно.
    None — если обрезка не было или модель изменила текст: тогда остаётся её строка.
    """

    model = " ".join(model_text.split())
    line = " ".join(_LINE_NO_RE.sub("", source_line).split())
    if not model or model == line or not line.startswith(model):
        return None
    return line if _DROPPED_SYSTEM_RE.search(line[len(model) :]) else None


def _install_source_line_restore(pipeline) -> None:
    """Система не теряется, когда модель укорачивает строку позиции, и есть в красных строках.

    Для пронумерованных строк прототип берёт текст позиции из ответа модели, а система в колонке A
    читается только из этого текста. Строку «(проблема: …)» прототип пишет без колонки «Система».
    """

    if hasattr(pipeline, "_problem_output_row"):
        problem_row = getattr(pipeline, "_ameri_original_problem_row", None) or pipeline._problem_output_row
        pipeline._ameri_original_problem_row = problem_row
        pipeline._problem_output_row = lambda item, reason: with_system_column(problem_row(item, reason))

    if not hasattr(pipeline, "stitch_model_chunks"):
        return
    original = getattr(pipeline, "_ameri_original_stitch", None) or pipeline.stitch_model_chunks
    pipeline._ameri_original_stitch = original

    def stitch_model_chunks(client, *, chunks, **kwargs):
        result = original(client, chunks=chunks, **kwargs)
        lines = {no: text for chunk in chunks for no, text in _CHUNK_BLOCK_RE.findall(chunk.text)}
        positions = []
        for position in result.response.positions:
            line = lines.get(str(position.source_no))
            restored = restored_source_text(position.source_text, line) if line else None
            position = _with_source_text(position, restored) if restored else position
            positions.append(without_marker_thickness(position, getattr(pipeline, "_ameri_unclear_patterns", ())))
        return replace(result, response=replace(result.response, positions=tuple(positions)))

    pipeline.stitch_model_chunks = stitch_model_chunks


# Диаметр в записи тройника: «ø200», «ф250», «560». Число перед «гр», «°», «шт», «м» — угол или количество.
_TEE_D = r"(?:[øØ⌀∅фФdD]\s*)?(\d{2,4})(?![\d.,]*\s*(?:°|гр|град|шт|мп|м\.|м\b))"
_TEE_DIAMETERS_RE = re.compile(rf"{_TEE_D}(?:\s*(?:-{{1,2}}|–|/)\s*{_TEE_D}){{1,2}}", re.IGNORECASE)


def round_tee_diameters(source_text: str) -> tuple[float, float] | None:
    """Магистраль и ответвление круглого тройника из строки: ответвление — меньший диаметр.

    «ø200-ø200-ø150», «315--250--315», «ф250/ф160»; при трёх разных диаметрах магистраль — больший.
    None — если в строке нет двух-трёх диаметров подряд.
    """

    text = _QTY_TAIL_RE.sub("", _SYSTEM_TAIL_RE.sub("", _plain_item_text(source_text)))
    match = _TEE_DIAMETERS_RE.search(text)
    if match is None:
        return None
    diameters = [float(value) for value in re.findall(_TEE_D, match.group(0), re.IGNORECASE)]
    return max(diameters), min(diameters)


def round_tee_from_text(position):
    """Размеры круглого тройника — из строки, а не от модели: в длинной части она путает ответвление с магистралью."""

    if getattr(position, "element_type", None) != "tee_round_round":
        return position
    diameters = round_tee_diameters(getattr(position, "source_text", "") or "")
    if diameters is None:
        return position
    main, branch = diameters
    if position.size.get("d") == main and position.size.get("branch_d") == branch:
        return position
    questions = tuple(q for q in position.questions if q.code not in {"missing_size_d", "missing_size_branch_d"})
    return replace(position, size={**position.size, "d": main, "branch_d": branch}, questions=questions)


def _install_tee_branch(pipeline) -> None:
    """Круглый тройник: ответвление — меньший диаметр из строки; длину потом ставит прототип (врезка + 300)."""

    if not hasattr(pipeline, "with_standard_tee_equal_branch"):
        return
    original = getattr(pipeline, "_ameri_original_tee_equal_branch", None) or pipeline.with_standard_tee_equal_branch
    pipeline._ameri_original_tee_equal_branch = original
    pipeline.with_standard_tee_equal_branch = lambda position: original(round_tee_from_text(position))


LONG_STRAIGHT_CATEGORY = "нестандарт фасон"
STRAIGHT_TYPES = ("straight_round", "straight_rect")
STANDARD_PIECE_MM = Decimal("1500")
ONE_PIECE_MAX_MM = Decimal("2000")
# «2 шт по 2 м», «3 шт. по 1,8 мп»: штуки и длина одной штуки в метрах. «по 2000 мм» сюда не входит.
_PIECES_OF_METERS_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*шт\.?\s*по\s*(\d+(?:[.,]\d+)?)\s*(?:м\.?\s*п\.?|п\.?\s*м\.?|м\.?)(?!\w)", re.IGNORECASE
)


def pieces_of_meters(text: str) -> tuple[float, float] | None:
    """(штук, длина одной штуки в мм) из «N шт по M м»; None — если такой связки в строке нет."""

    match = _PIECES_OF_METERS_RE.search(text or "")
    if match is None:
        return None
    qty, meters = (Decimal(group.replace(",", ".")) for group in match.groups())
    return float(qty), float(meters * 1000)


def _install_long_straight_as_nonstandard(pipeline) -> None:
    """Прямик длиннее 1500 мм — нестандарт (раскрой 1,5, работа 3) при любом числе штук.

    Прототип давал нескольким таким штукам свои 1,5 / 1,5 (прямоугольным 1,7 / 1,7) — решение заказчика 2026-10-30.
    «N шт по M м» — N штук длиной M·1000 мм, как «L=…»: прототип при штуках и метрах в одной строке
    брал длину у модели (решение заказчика 2026-11-01).
    """

    if not hasattr(pipeline, "_straight_piece_adjustment"):
        return
    original = getattr(pipeline, "_ameri_original_straight_piece", None) or pipeline._straight_piece_adjustment
    pipeline._ameri_original_straight_piece = original
    long_categories = set(getattr(pipeline, "LONG_MULTI_COEFFICIENTS", {}))
    explicit_length = getattr(pipeline, "_explicit_piece_length_mm", lambda text: None)

    def _straight_piece_adjustment(position):
        text = position.source_text or ""
        pieces = pieces_of_meters(text)
        if pieces is not None and position.element_type in STRAIGHT_TYPES and explicit_length(text) is None:
            qty, length_mm = pieces
            category = LONG_STRAIGHT_CATEGORY if Decimal(str(length_mm)) > STANDARD_PIECE_MM else None
            return replace(position, qty=qty, length_mm=length_mm), None, category
        updated, problem, category = original(position)
        return updated, problem, LONG_STRAIGHT_CATEGORY if category in long_categories else category

    pipeline._straight_piece_adjustment = _straight_piece_adjustment


def _install_short_meters_as_one_piece(pipeline) -> None:
    """Метраж больше 1500 и до 2000 мм включительно («2 м», «1,8 мп») — одна штука, нестандарт 1,5 / 3.

    Прототип резал его по Q37 на 1500 + остаток. Метраж больше 2 м по-прежнему режет прототип
    (решение заказчика 2026-11-01). Сюда же приходит метраж, пересчитанный из м².
    """

    if not hasattr(pipeline, "_meter_segment_rows"):
        return
    original = getattr(pipeline, "_ameri_original_meter_segments", None) or pipeline._meter_segment_rows
    pipeline._ameri_original_meter_segments = original

    def _meter_segment_rows(position, coefficients, *, total_meters, system, connection_type):
        total_mm = Decimal(str(total_meters)) * 1000
        if not STANDARD_PIECE_MM < total_mm <= ONE_PIECE_MAX_MM:
            return original(
                position, coefficients, total_meters=total_meters, system=system, connection_type=connection_type
            )
        row = pipeline.position_to_output_row(
            replace(position, qty=1, length_mm=float(total_mm)),
            coefficients,
            system=system,
            connection_type=connection_type,
        )
        if row.purchased or row.l is None:
            return [row]
        l_value, m_value = coefficients.for_element(LONG_STRAIGHT_CATEGORY, length_mm=total_mm)
        multiplier = getattr(pipeline, "_special_price_multiplier", lambda text: Decimal(1))(position.source_text or "")
        return [replace(row, l=Decimal(str(l_value)) * multiplier, m=thin_wall_work_m(m_value, row.thickness_mm))]

    pipeline._meter_segment_rows = _meter_segment_rows


THIN_WALL_MM = Decimal(2)
THIN_WALL_WORK_EXTRA = Decimal("0.15")


def thin_wall_work_m(m, thickness_mm):
    """Коэффициент на работу при стенке ровно 2 мм — на 0,15 больше (решение заказчика 2026-11-12, Q55)."""

    if m is None or thickness_mm is None or Decimal(str(thickness_mm)) != THIN_WALL_MM:
        return m
    return Decimal(str(m)) + THIN_WALL_WORK_EXTRA


def _install_thin_wall_work(pipeline) -> None:
    """Стенка 2 мм — работа + 0,15 у любой рассчитанной строки: прямика, фасона, нестандарта, шибера, клапана, врезки.

    Ставится последней обёрткой `position_to_output_row`: шибер, клапан и врезка задают M в прототипе мимо таблицы
    коэффициентов. Метраж 1,5–2 м перезаписывает M после этой обёртки и добавляет надбавку сам.
    """

    if not hasattr(pipeline, "position_to_output_row"):
        return
    current = pipeline.position_to_output_row
    # Обёртку соединений `_install_harness` ставит заново перед этой, поэтому снимаем только свою.
    original = getattr(current, "_ameri_thin_wall_inner", current)

    def position_to_output_row(*args, **kwargs):
        row = original(*args, **kwargs)
        m = getattr(row, "m", None)
        if getattr(row, "purchased", False) or m is None or not is_dataclass(row):
            return row
        return replace(row, m=thin_wall_work_m(m, row.thickness_mm))

    position_to_output_row._ameri_thin_wall_inner = original
    pipeline.position_to_output_row = position_to_output_row


def compile_unclear_markers(markers) -> tuple:
    """Регулярные выражения «непонятных уточнений» клиента из params.yaml (`unclear_markers`)."""

    return tuple(re.compile(str(pattern), re.IGNORECASE) for pattern in markers or ())


def unclear_fragment(text: str, patterns) -> str | None:
    """Первый непонятный фрагмент строки («ш20») или None."""

    for pattern in patterns:
        match = pattern.search(text or "")
        if match:
            return match.group(0).strip()
    return None


def without_marker_thickness(position, patterns):
    """«ш20» модель читает как толщину 20 мм, и позиция уходит в покупные с 0 ₽: сбрасываем такую толщину."""

    fragment = unclear_fragment(getattr(position, "source_text", ""), patterns)
    thickness = getattr(position, "thickness_mm", None)
    if fragment is None or not isinstance(thickness, (int, float)) or isinstance(thickness, bool):
        return position
    numbers = re.findall(r"\d+(?:[.,]\d+)?", fragment)
    if numbers and float(numbers[-1].replace(",", ".")) == float(thickness):
        return replace(position, thickness_mm=None)
    return position


def _install_unclear_markers(pipeline, markers) -> None:
    """Строки с непонятным уточнением («ш20») считаются по понятной части, красятся и получают «УТОЧНИТЬ».

    Решение заказчика 2026-10-31. Красную строку и «(проблема: …)» рисует прототип, если у строки есть `problem`.
    """

    pipeline._ameri_unclear_patterns = compile_unclear_markers(markers)
    if not hasattr(pipeline, "_output_rows_for_position"):
        return
    original = getattr(pipeline, "_ameri_original_output_rows", None) or pipeline._output_rows_for_position
    pipeline._ameri_original_output_rows = original

    def _output_rows_for_position(position, *args, **kwargs):
        rows = original(position, *args, **kwargs)
        fragment = unclear_fragment(getattr(position, "source_text", ""), pipeline._ameri_unclear_patterns)
        if fragment is None:
            return rows
        note = f"{UNCLEAR_PREFIX}: что значит «{fragment}»?"
        return [replace(row, problem=row.problem or note) for row in rows]

    pipeline._output_rows_for_position = _output_rows_for_position


def transition_rect_round_area(a_mm, b_mm, d_out_mm, length_mm):
    """Площадь перехода прямоугольник–круг по эталонной расчётке (лист «расчет площади», блок K51:M56).

    В прототипе в K52 стоял диаметр круга вместо длины перехода: `K52 = M54/1000/((K51−M53/1000)/2)`.
    Остальное — как в прототипе (формулы и округление те же).
    """

    from duct_calc import formulas as f

    a = f.decimal(a_mm) / f.MM_TO_M
    b = f.decimal(b_mm) / f.MM_TO_M
    d_out = f.decimal(d_out_mm) / f.MM_TO_M
    length = f.decimal(length_mm) / f.MM_TO_M
    pi, deg = f.PI_314, f.PI_314 / f.Decimal(180)

    k51 = (2 * a + 2 * b) / pi
    denominator = (k51 - d_out) / 2
    if denominator == 0:
        raise f.CalculationNeedsInput(
            "Переход прямоугольник-круг: невозможно вычислить угол", code="invalid_geometry"
        )
    k53 = f._atan(length / denominator) / deg
    cosine = f._cos(k53 * deg)
    if cosine == 0:
        raise f.CalculationNeedsInput(
            "Переход прямоугольник-круг: нулевая косинусная проекция", code="invalid_geometry"
        )
    k54 = (k51 / 2) / cosine
    k55 = (d_out / 2) / cosine
    asin_a = f._asin(a / 2 / k54, context="Переход прямоугольник-круг, сторона a")
    asin_b = f._asin(b / 2 / k54, context="Переход прямоугольник-круг, сторона b")
    k57 = f.Decimal("0.5") * f._sqrt(k54 * k54 - (a / 2) * (a / 2), context="переход прямоугольник-круг") * a
    k59 = f.Decimal("0.5") * f._sqrt(k54 * k54 - (b / 2) * (b / 2), context="переход прямоугольник-круг") * b
    k60 = 4 * asin_a / deg + 4 * asin_b / deg
    value = abs(
        (2 * k57 + 2 * k59)
        - (pi * k55 * k55 * k60 / 360)
        + (2 * a + 2 * b) * f.Decimal("0.05")
        + pi * d_out * f.Decimal("0.05")
    )
    return f.roundup(value, 2)


def _install_rect_round_transition(pipeline) -> None:
    """Переход прямоугольник–круг считается с длиной перехода, как в эталонной расчётке."""

    if not hasattr(pipeline, "transition_rect_round"):
        return
    pipeline.transition_rect_round = transition_rect_round_area


RECT_ROUND_TRANSITION_CATEGORY = "фасон цилиндр"


def _install_rect_round_as_round_fitting(pipeline) -> None:
    """Переход прямоугольник–круг — стандартный круглый фасон (раскрой 1,5, работа 2,7), а не нестандарт.

    Прототип относил его к «нестандарт фасон» (работа 3). Решение заказчика 2026-11-02 (Q54).
    """

    categories = getattr(pipeline, "COEFFICIENT_CATEGORY", None)
    if not isinstance(categories, dict) or "transition_rect_round" not in categories:
        return
    pipeline.COEFFICIENT_CATEGORY = {**categories, "transition_rect_round": RECT_ROUND_TRANSITION_CATEGORY}


def _install_offset_rect_2(pipeline) -> None:
    """Утка в двух плоскостях: сторона a идёт со сдвигом h1, b — с h2 (ячейка M120 эталона).

    Прототип ставил наоборот (a — со вторым сдвигом); меняем сдвиги местами перед его формулой.
    """

    if not hasattr(pipeline, "offset_rect_2"):
        return
    original = getattr(pipeline, "_ameri_original_offset_rect_2", None) or pipeline.offset_rect_2
    pipeline._ameri_original_offset_rect_2 = original
    pipeline.offset_rect_2 = lambda a, b, length, offset_1, offset_2: original(a, b, length, offset_2, offset_1)


MASS_FORMULA = "=G{row}*I{row}*K{row}*L{row}+(R{row}-O{row})/2.5/J{row}"


def _install_mass_formula() -> None:
    """Колонка S «Масса»: формула шаблона (с раскроем и весом соединений), а не упрощённая G·I·K."""

    try:
        from duct_calc import xlsx_out
    except ImportError:
        return
    if not hasattr(xlsx_out, "_write_row_formulas"):
        return
    original = getattr(xlsx_out, "_ameri_original_row_formulas", None) or xlsx_out._write_row_formulas
    xlsx_out._ameri_original_row_formulas = original

    def _write_row_formulas(sheet, row: int) -> None:
        original(sheet, row)
        sheet[f"S{row}"] = MASS_FORMULA.format(row=row)

    xlsx_out._write_row_formulas = _write_row_formulas


def _install_harness(harness_dir: Path | None) -> None:
    """Подключить Харнес к прототипу duct-calc: правила разбора, ключевые слова, решения Q38 и Q39.

    Поверх прототипа: ХИМВЕНТ на названном элементе считается, отдельный фланец или раструб
    попадает в стоимость соединения, система из строки не теряется, если модель её отбросила,
    ответвление круглого тройника — меньший диаметр из строки, прямик длиннее 1500 мм — нестандарт,
    метраж до 2 м включительно и «N шт по M м» не режутся на 1500 + остаток;
    формулы по эталонной расчётке: переход прямоугольник–круг с длиной, утка в двух плоскостях (a с h1, b с h2),
    масса в колонке S по формуле шаблона; переход прямоугольник–круг — круглый фасон (работа 2,7);
    стенка 2 мм — работа + 0,15.
    """

    from duct_calc import pipeline

    _install_decisions(pipeline)
    _install_coupling_as_socket(pipeline)
    _install_catalog_line_rules(pipeline)
    _install_source_line_restore(pipeline)
    _install_tee_branch(pipeline)
    _install_long_straight_as_nonstandard(pipeline)
    _install_short_meters_as_one_piece(pipeline)
    _install_rect_round_transition(pipeline)
    _install_rect_round_as_round_fitting(pipeline)
    _install_offset_rect_2(pipeline)
    _install_mass_formula()
    _install_thin_wall_work(pipeline)

    original = getattr(pipeline, "_ameri_original_prompt", None) or pipeline.build_system_prompt
    pipeline._ameri_original_prompt = original
    rules = duct_parse_rules(harness_dir)
    pipeline.build_system_prompt = (lambda: original() + "\n\n" + rules) if rules else original

    params = duct_params(harness_dir)
    _install_unclear_markers(pipeline, params.get("unclear_markers"))
    for key, attr in _KEYWORD_LISTS.items():
        base = getattr(pipeline, f"_ameri_original_{attr}", None) or getattr(pipeline, attr)
        setattr(pipeline, f"_ameri_original_{attr}", base)
        extra = tuple(str(word).lower() for word in params.get(key) or ())
        setattr(pipeline, attr, tuple(base) + extra)


_RETRYABLE_HTTP_RE = re.compile(r"\bHTTP (?:5\d\d|429)\b")


def is_no_connection(error: BaseException) -> bool:
    """Ошибка клиента модели прототипа — сбой связи с DeepSeek, а не поломка разбора.

    Сетевую ошибку прототип оборачивает (`from error`), код HTTP пишет только в тексте.
    """

    return isinstance(error.__cause__, httpx.RequestError) or bool(_RETRYABLE_HTTP_RE.search(str(error)))


NO_POSITIONS_TEXT = (
    "Расчётка не построена: в файле не нашлось ни одной позиции с размерами и количеством. "
    "Уточните у клиента сечения, длины и количества изделий или спросите ассистента, что запросить."
)


def duct_calc_text(
    *,
    text: str,
    connection_label: str,
    duct_calc_dir: Path,
    base_url: str,
    api_key: str,
    model: str,
    harness_dir: Path | None = None,
) -> ActionResult:
    """Расчётка по списку позиций, введённому прямо в окне чата."""

    payload = text.strip()
    if not payload:
        return ActionResult(
            "Для расчётки приложите файл спецификации или напишите список позиций в сообщении."
        )
    with tempfile.TemporaryDirectory() as tmp:
        source_name = "позиции-из-чата.md"
        source = Path(tmp) / source_name
        source.write_text(payload + "\n", encoding="utf-8")
        result = duct_calc(
            spec=Attachment(id=0, name=source_name, path=source, size=source.stat().st_size),
            connection_label=connection_label,
            duct_calc_dir=duct_calc_dir,
            base_url=base_url,
            api_key=api_key,
            model=model,
            harness_dir=harness_dir,
        )
    prefix = f"Расчётка по файлу «{source_name}»"
    if result.text.startswith(prefix):
        return ActionResult(text=result.text.replace(prefix, "Расчётка по тексту из чата", 1), files=result.files)
    return result


def duct_calc(
    *,
    spec: Attachment,
    connection_label: str,
    duct_calc_dir: Path,
    base_url: str,
    api_key: str,
    model: str,
    harness_dir: Path | None = None,
) -> ActionResult:
    """Расчётка воздуховодов по вложенной Спецификации (прототип duct-calc)."""

    problem = key_problem(api_key)
    if problem:
        return ActionResult(text=problem)
    _import_duct_calc(duct_calc_dir)
    _install_harness(harness_dir)
    from duct_calc.model_client import DeepSeekClient, ModelClientConfig, ModelClientError
    from duct_calc.pipeline import PipelineNeedsInput, run_specification_pipeline

    client = DeepSeekClient(
        ModelClientConfig(
            base_url=base_url,
            api_key=api_key,
            model=model,
            # Прототип передаёт значение в httpx как есть, поэтому соединение и ответ ограничены раздельно.
            # Ограничение — на каждую часть спецификации (~90 строк); один повтор при сбое делает прототип.
            timeout_seconds=DEEPSEEK_TIMEOUT,
        )
    )
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp) / f"расчетка_{spec.path.stem}.xlsx"
        template = duct_calc_dir / "data" / DUCT_TEMPLATE_NAME
        material_price = template_material_price(template)
        if material_price is not None:
            # Без числа в шаблоне прототип сам остановится с понятной ошибкой.
            _install_flange_price(material_price)
        connection = CONNECTION_TYPES[connection_label]

        def run_lines() -> tuple[object, str]:
            # Таблицы .md/.odt/.csv/.xlsx без «№» прототип разбирает хуже, чем строки заказа Word: передаём ему
            # спецификацию построчно «Наименование — количество ед.», без шапки и номеров строк.
            source = Path(tmp) / f"{spec.path.stem}.md"
            source.write_text(spec_lines_text(spec.path) or "", encoding="utf-8")
            result = run_specification_pipeline(
                source_path=source,
                output_path=output,
                connection_type=connection,
                template_path=template,
                model_client=client,
            )
            return result, f"Позиций: {result.completeness.model_position_count}."

        suffix = spec.path.suffix.lower()
        try:
            if suffix == ".csv":
                # Сначала CSV-модуль прототипа (свой формат выгрузки); обычную таблицу он не читает.
                from duct_calc.csv_pipeline import run_csv_pipeline

                try:
                    result = run_csv_pipeline(
                        source_path=spec.path,
                        output_path=output,
                        connection_type=connection,
                        template_path=template,
                        model_client=client,
                    )
                    summary = f"Позиций: {result.source_item_count}, строк в расчётке: {result.output_row_count}."
                except (ValueError, KeyError) as error:
                    if isinstance(error, PipelineNeedsInput):
                        raise
                    result, summary = run_lines()
            elif suffix in {".md", ".odt"} or (suffix == ".xlsx" and spec_lines_text(spec.path) is not None):
                result, summary = run_lines()
            else:
                result = run_specification_pipeline(
                    source_path=spec.path,
                    output_path=output,
                    connection_type=connection,
                    template_path=template,
                    model_client=client,
                )
                summary = f"Позиций: {result.completeness.model_position_count}."
        except PipelineNeedsInput as error:
            return ActionResult(text=f"Нужно уточнение, расчётка не построена: {error}")
        except ModelClientError as error:
            if not is_no_connection(error):
                raise
            return ActionResult(text=NO_CONNECTION_MESSAGE)
        except ValueError as error:
            if "без позиций" not in str(error):
                raise
            # Прототип не строит пустую расчётку: в файле нет ни одной позиции с размером или количеством.
            return ActionResult(text=NO_POSITIONS_TEXT)
        lines = [f"Расчётка по файлу «{spec.name}» готова ({connection_label.lower()}). {summary}"]
        red = red_positions(output, kind="problem")
        if red:
            lines.append(
                "Красные позиции — не посчитаны, нужно уточнить:\n" + "\n".join(f"- {item}" for item in red)
            )
        unclear = red_positions(output, kind="unclear")
        if unclear:
            lines.append(
                "Красные позиции с пометкой «УТОЧНИТЬ» — посчитаны по понятной части, "
                "цену подтвердите у клиента:\n" + "\n".join(f"- {item}" for item in unclear)
            )
        lines += result_notes(output, connection_label)
        notes = [manager_warning(w) for w in result.warnings if _COEFFICIENT_NOTE.fullmatch(w)]
        warnings = [w for w in result.warnings if not _COEFFICIENT_NOTE.fullmatch(w)]
        lines += notes
        if warnings:
            lines.append("Предупреждения: " + "; ".join(warnings))
        return ActionResult(text="\n\n".join(lines), files=[(output.name, output.read_bytes())])


def _positions_word(count: int) -> str:
    if count % 100 in range(11, 15):
        return "позиций"
    return {1: "позиция", 2: "позиции", 3: "позиции", 4: "позиции"}.get(count % 10, "позиций")


def assemble_drawing_spec(spec: Attachment) -> ActionResult:
    """Шаг 1 для чертёжной спецификации: склейка позиций кодом, плоский `.xlsx` на проверку.

    Модель и прототип не вызываются, ключ не нужен. Менеджер правит таблицу и сам шлёт её
    на расчётку видом «Обычная таблица» — как любую плоскую заявку.
    """

    try:
        positions = drawing_spec.assemble_positions(spec.path)
    except drawing_spec.DrawingSpecError as error:
        return ActionResult(str(error))
    count = len(positions)
    text = (
        f"Собрали плоскую спецификацию ({count} {_positions_word(count)}) из файла «{spec.name}». "
        "Модель его не разбирала и не считала. Проверьте таблицу и отправьте её на расчётку "
        "видом «Обычная таблица»."
    )
    return ActionResult(text, files=[(drawing_spec.flat_name(spec.name), drawing_spec.flat_xlsx(positions))])
