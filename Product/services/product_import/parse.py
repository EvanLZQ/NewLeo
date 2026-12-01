"""Read the template workbook and the images zip into plain Python data."""
import html
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Dict, List, Optional

from .schema import BY_KEY, COLUMNS, header_lookup
from .issues import Issues

SHEET_NAME = 'Products'
IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.webp'}
SWATCH_DIR = '_swatches'
_CAROUSEL = re.compile(r'^(\d{1,3})(?:[-_ .].*)?$')
_DETAIL = re.compile(r'^detail[-_ ]?(\d{1,3})(?:[-_ .].*)?$', re.I)


@dataclass
class Row:
    number: int                 # Excel row number (1-based), for the report
    values: Dict[str, object]   # column key -> cleaned value (None = empty)


@dataclass
class Sheet:
    rows: List[Row] = field(default_factory=list)
    columns: List[str] = field(default_factory=list)   # keys present in the header


def clean_cell(value):
    """Excel cell -> None / str. Numbers come back as text without '.0'."""
    if value is None:
        return None
    if isinstance(value, bool):
        return 'TRUE' if value else 'FALSE'
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).replace('\r\n', '\n').replace('\r', '\n')
    text = html.unescape(text).strip()
    return text or None


def read_sheet(file_obj, issues: Issues) -> Sheet:
    from openpyxl import load_workbook

    try:
        wb = load_workbook(file_obj, data_only=True, read_only=True)
    except Exception as exc:  # noqa: BLE001 - any unreadable file
        issues.error(None, None, None, f'Excel 文件无法读取：{exc}')
        return Sheet()

    ws = wb[SHEET_NAME] if SHEET_NAME in wb.sheetnames else wb.worksheets[0]
    raw = list(ws.iter_rows(values_only=True))
    wb.close()
    if not raw:
        issues.error(None, None, None, 'Excel 是空的')
        return Sheet()

    lookup = header_lookup()
    keys: List[Optional[str]] = []
    for i, cell in enumerate(raw[0]):
        name = clean_cell(cell)
        key = lookup.get(name.lower()) if name else None
        if name and key is None:
            issues.warning(1, name, None, '不认识的列，已忽略')
        if key and key in keys:
            issues.error(1, name, None, '列重复')
            key = None
        keys.append(key)

    present = [k for k in keys if k]
    missing = [c.key for c in COLUMNS if c.key not in present and c.key in ('model_number', 'sku')]
    for key in missing:
        issues.error(1, key, None, f'缺少必需的列 {key}（{BY_KEY[key].zh}）')
    if missing:
        return Sheet(columns=present)

    start = 1
    # Row 2 of the template is the Chinese header / help row: skip it.
    if len(raw) > 1:
        second = [clean_cell(v) for v in raw[1]]
        hits = sum(1 for k, v in zip(keys, second) if k and v and lookup.get(v.lower()) == k)
        if hits >= 2:
            start = 2

    sheet = Sheet(columns=present)
    for offset, values in enumerate(raw[start:], start=start + 1):
        row = {}
        for key, cell in zip(keys, values):
            if key:
                row[key] = clean_cell(cell)
        if any(v is not None for v in row.values()):
            sheet.rows.append(Row(offset, row))
    if not sheet.rows:
        issues.error(None, None, None, '表里没有数据行')
    return sheet


@dataclass
class ZipEntry:
    name: str           # full path inside the zip
    filename: str       # last path part


@dataclass
class SkuFiles:
    carousel: Dict[int, ZipEntry] = field(default_factory=dict)   # order -> file
    detail: Dict[int, ZipEntry] = field(default_factory=dict)
    tryon: Optional[ZipEntry] = None
    mask: Optional[ZipEntry] = None


@dataclass
class ZipIndex:
    zf: Optional[zipfile.ZipFile] = None
    skus: Dict[str, SkuFiles] = field(default_factory=dict)
    swatches: Dict[str, ZipEntry] = field(default_factory=dict)   # lower filename -> entry
    folder_case: Dict[str, str] = field(default_factory=dict)     # lower folder -> folder

    def read(self, entry: ZipEntry) -> bytes:
        return self.zf.read(entry.name)


def _skip(path: PurePosixPath) -> bool:
    return (any(p.startswith('__MACOSX') for p in path.parts)
            or path.name.startswith('.') or path.name == 'Thumbs.db')


def index_zip(file_obj, issues: Issues) -> ZipIndex:
    try:
        zf = zipfile.ZipFile(file_obj)
    except zipfile.BadZipFile:
        issues.error(None, 'zip', None, '图片文件不是有效的 zip')
        return ZipIndex()

    paths = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        path = PurePosixPath(info.filename.replace('\\', '/').lstrip('/'))
        if not _skip(path):
            paths.append((info.filename, path))

    # Tolerate one wrapping folder ("images/3206-BLK-001/01-front.jpg").
    tops = {p.parts[0] for _, p in paths}
    strip = 0
    if (len(tops) == 1 and SWATCH_DIR not in tops
            and paths and all(len(p.parts) >= 3 for _, p in paths)):
        strip = 1
        issues.warning(None, 'zip', next(iter(tops)), 'zip 外面多包了一层文件夹，已自动忽略')

    index = ZipIndex(zf=zf)
    for name, path in paths:
        parts = path.parts[strip:]
        if len(parts) != 2:
            issues.warning(None, 'zip', name, '文件不在 <SKU>/ 或 _swatches/ 文件夹里，已忽略')
            continue
        folder, filename = parts
        entry = ZipEntry(name, filename)
        stem, ext = PurePosixPath(filename).stem, PurePosixPath(filename).suffix.lower()
        if ext not in IMAGE_EXTS:
            issues.warning(None, 'zip', name, '不是图片（jpg/png/webp），已忽略')
            continue
        if folder == SWATCH_DIR:
            index.swatches[filename.lower()] = entry
            continue
        files = index.skus.setdefault(folder, SkuFiles())
        index.folder_case[folder.lower()] = folder
        low = stem.lower()
        m = _CAROUSEL.match(stem)
        d = _DETAIL.match(stem)
        if low == 'tryon':
            if files.tryon:
                issues.error(None, 'zip', name, '同一个 SKU 有两张 tryon 图')
            files.tryon = entry
        elif low == 'mask':
            if files.mask:
                issues.error(None, 'zip', name, '同一个 SKU 有两张 mask 图')
            files.mask = entry
        elif m:
            order = int(m.group(1))
            if order in files.carousel:
                issues.error(None, 'zip', name,
                             f'编号 {order:02d} 重复（{files.carousel[order].filename}）')
            files.carousel[order] = entry
        elif d:
            files.detail[int(d.group(1))] = entry
        else:
            issues.warning(None, 'zip', name,
                           '文件名不符合规则（01-front.jpg / tryon.png / mask.png / detail-01.jpg），已忽略')
    return index
