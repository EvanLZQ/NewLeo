"""Read the lens price files into ParsedBlock objects.

Two layouts are understood (detected per header row):

* v3 (boss files of 2026-11-29, "Economic Final" / "Premium Final"): one
  row per index and steep-meridian range, see `_parse_rows_v3`.
* v2 (price_v2.xlsx, 2026-11): one row per sphere power, see below.


No database access: `parse_workbook(fileobj, sheet_to_line, cfg, overrides)`
returns a ParseResult with blocks, errors and warnings. Errors stop an
import; warnings are written to the import report.

v2 layout (one sheet per product line):

    header row   Steep Meridian | Limitation S | Limitation C | Index |
                 Recommendation | Rationale | Prescription Type | Lens Type |
                 Color | Depth | Coating | Material | Sphere/Cylinder | cyl...
    first row    block texts + the first steep-meridian sub-row
    more rows    further sub-rows (Steep Meridian + Limitation + label), notes
    every row    sphere power under Sphere/Cylinder and a price / N per cyl

Columns are found by header text (aliases below), never by position, so
reordering columns is harmless. Known quirks of price_v2.xlsx that are
accepted: "Recommended" / blank header for the label column, "Coating Main"
for Depth, U+2011 hyphens, "±", depth "0.8", "a≤S≤b" written backwards, two
spellings of "Free Upgrade to (Index) 1.56", blank cells (= N, warned).
"""
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import openpyxl
from openpyxl.utils import get_column_letter, column_index_from_string

from . import config as C

CENTS = Decimal("0.01")
MAX_PRICE = Decimal("100000")

COLUMN_ALIASES = {
    "steep meridian": "steep", "recommended se": "steep",
    "limitation s": "lim_s", "limitation c": "lim_c",
    "index": "index",
    "recommendation": "label", "recommended": "label",
    "rationale": "rationale",
    "prescription type": "rx_type", "lens type": "lens_type",
    "color": "color", "colour": "color",
    "depth": "depth", "coating main": "depth",
    "coating": "coating", "material": "material",
    "sphere/cylinder": "sphere", "shpere/cylinder": "sphere",
}
REQUIRED = ("steep", "lim_s", "lim_c", "index", "rx_type", "lens_type", "sphere")


@dataclass
class Problem:
    level: str      # "error" / "warning"
    sheet: str
    cell: str
    message: str

    def as_dict(self):
        return {"level": self.level, "sheet": self.sheet, "cell": self.cell, "message": self.message}

    def __str__(self):
        where = f"{self.sheet}!{self.cell}" if self.cell else self.sheet
        return f"{self.level:7} {where}: {self.message}"


def _d(v):
    return Decimal(v) if v not in (None, "") else None


def _s(v):
    return str(v) if v is not None else None


@dataclass
class SubRow:
    """One labelled row of a block.

    v2: a steep-meridian range + Limitation S/C + label (prices are in the
    block grid). v3: additionally the row's own sphere range, its price per
    cylinder band, ADD range, rationale and special rules, so a row is
    self-contained (E!18: 1.74 sphere -12.25 ~ -15.00 only with C=0.00)."""
    steep_min: Decimal
    steep_max: Decimal          # Decimal("99") for "~ Above"
    s_min: Decimal
    s_max: Decimal
    c_min: Decimal
    c_max: Decimal
    c_gt: bool                  # True: |C| must be > c_min ("C>-2.00")
    label: str                  # RECOMMENDED / AVAILABLE / FREE_UPGRADE / RECOMMENDED_IF_UNAVAILABLE
    upgrade_to: Decimal = None  # FREE_UPGRADE: delivered index
    raw: dict = field(default_factory=dict)
    row: int = 0
    # ── v3 only ─────────────────────────────────────────────────────────────
    rationale: str = ""
    sph_lo: Decimal = None      # |S| range of the row ("Sphere/Cylinder" column)
    sph_hi: Decimal = None
    sph_sign: str = ""          # "-" / "+" / "±" ("" = either)
    bands: list = None          # [(|C| min, |C| max, price or None)] = the cylinder columns
    plus_only: dict = None      # {"s_max": D, "c_max": D}: limits when S' > 0
    add_min: Decimal = None
    add_max: Decimal = None
    stock_quarter: bool = False  # 80% gray/brown stock-lens row (25-degree rule)
    if_unavailable: Decimal = None  # RECOMMENDED_IF_UNAVAILABLE: the index whose absence makes it Recommended

    @property
    def is_v3(self):
        return self.bands is not None

    def limitation_ok(self, s, c):
        if not (self.s_min <= s <= self.s_max):
            return False
        if self.c_gt:
            return c > self.c_min
        return self.c_min <= c <= self.c_max

    def covers(self, m):
        return self.steep_min <= m <= self.steep_max

    def band_of(self, c):
        """Index of the cylinder band holding |C| (v3), or None."""
        for i, (lo, hi, _) in enumerate(self.bands or []):
            if lo <= c <= hi:
                return i
        return None

    def sphere_ok(self, sph):
        """Signed S' inside the row's sphere range (v3)."""
        mag = abs(sph)
        if not (self.sph_lo <= mag <= self.sph_hi):
            return False
        if sph != 0 and self.sph_sign in ("-", "+"):
            return (sph < 0) == (self.sph_sign == "-")
        return True

    def as_dict(self):
        d = {
            "steep_min": str(self.steep_min), "steep_max": str(self.steep_max),
            "s_min": str(self.s_min), "s_max": str(self.s_max),
            "c_min": str(self.c_min), "c_max": str(self.c_max), "c_gt": self.c_gt,
            "label": self.label, "upgrade_to": str(self.upgrade_to) if self.upgrade_to else None,
            "raw": self.raw, "row": self.row,
        }
        if self.is_v3:
            d.update({
                "rationale": self.rationale,
                "sph_lo": str(self.sph_lo), "sph_hi": str(self.sph_hi), "sph_sign": self.sph_sign,
                "bands": [[str(lo), str(hi), _s(p)] for lo, hi, p in self.bands],
                "plus_only": {k: str(v) for k, v in self.plus_only.items()} if self.plus_only else None,
                "add_min": _s(self.add_min), "add_max": _s(self.add_max),
                "stock_quarter": self.stock_quarter, "if_unavailable": _s(self.if_unavailable),
            })
        return d

    @classmethod
    def from_dict(cls, d):
        r = cls(
            steep_min=Decimal(d["steep_min"]), steep_max=Decimal(d["steep_max"]),
            s_min=Decimal(d["s_min"]), s_max=Decimal(d["s_max"]),
            c_min=Decimal(d["c_min"]), c_max=Decimal(d["c_max"]), c_gt=bool(d["c_gt"]),
            label=d["label"], upgrade_to=Decimal(d["upgrade_to"]) if d.get("upgrade_to") else None,
            raw=d.get("raw") or {}, row=d.get("row") or 0)
        if d.get("bands") is not None:
            r.rationale = d.get("rationale") or ""
            r.sph_lo, r.sph_hi, r.sph_sign = Decimal(d["sph_lo"]), Decimal(d["sph_hi"]), d.get("sph_sign") or ""
            r.bands = [(Decimal(lo), Decimal(hi), _d(p)) for lo, hi, p in d["bands"]]
            po = d.get("plus_only")
            r.plus_only = {k: Decimal(v) for k, v in po.items()} if po else None
            r.add_min, r.add_max = _d(d.get("add_min")), _d(d.get("add_max"))
            r.stock_quarter = bool(d.get("stock_quarter"))
            r.if_unavailable = _d(d.get("if_unavailable"))
        return r


@dataclass
class ParsedBlock:
    line: str
    sheet: str
    source_row: int
    position: int
    rx_type: str = ""
    lens_type: str = ""
    color_group: str = ""
    colors: list = field(default_factory=list)
    is_generic_color: bool = False
    depths: list = field(default_factory=list)
    coating: str = "N"
    lens_index: Decimal = Decimal("0")
    material: str = ""
    rationale: str = ""
    notes: str = ""
    raw: dict = field(default_factory=dict)
    rows: list = field(default_factory=list)          # [SubRow]
    grid: dict = field(default_factory=dict)          # (|S|, |C|) -> Decimal
    refs: dict = field(default_factory=dict)          # (|S|, |C|) -> "N12"

    @property
    def depths_key(self):
        return ",".join(str(d) for d in sorted(self.depths))

    @property
    def product_key(self):
        """Everything but the index: one product, several indexes."""
        return (self.line, self.rx_type, self.lens_type, self.color_group, self.depths_key, self.coating)

    @property
    def key(self):
        return self.product_key + (self.lens_index,)

    def label(self):
        return (f"{self.sheet} row {self.source_row}: {self.raw.get('rx_type')} / {self.raw.get('lens_type')} / "
                f"{self.raw.get('color')} / {self.raw.get('depth')} / {self.raw.get('coating')} / {self.lens_index}")

    def grid_json(self):
        return {f"{s}|{c}": str(p) for (s, c), p in sorted(self.grid.items())}


@dataclass
class ParseResult:
    blocks: list = field(default_factory=list)
    problems: list = field(default_factory=list)
    sheets: dict = field(default_factory=dict)       # sheet name -> line code
    overrides_applied: list = field(default_factory=list)

    @property
    def errors(self):
        return [p for p in self.problems if p.level == "error"]

    @property
    def warnings(self):
        return [p for p in self.problems if p.level == "warning"]

    @property
    def ok(self):
        return not self.errors


# ── text helpers ─────────────────────────────────────────────────────────────

_DASHES = ("‑", "‐", "−", "–", "—")


def text(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    s = str(value)
    for ch in _DASHES:
        s = s.replace(ch, "-")
    s = s.replace(" ", " ").replace("\xa0", " ").replace("\uff0c", ", ")
    return re.sub(r"\s+", " ", s).strip()


def number(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value))
    try:
        return Decimal(text(value))
    except (InvalidOperation, ValueError):
        return None


def power(value):
    """Axis label → absolute power ('Plano' = 0)."""
    t = text(value).lower()
    if t == "plano":
        return Decimal("0.00")
    n = number(t.replace("+", "").replace("±", ""))
    return abs(n).quantize(CENTS, rounding=ROUND_HALF_UP) if n is not None else None


def _num(s):
    return abs(Decimal(s.replace("±", "").replace("+", "")))


_LIM_RANGE = re.compile(r"^([+±-]?\d+(?:\.\d+)?)\s*≤\s*([SC])\s*≤\s*([+±-]?\d+(?:\.\d+)?)$")
_LIM_LE = re.compile(r"^([SC])\s*(≤|<=)\s*([+±-]?\d+(?:\.\d+)?)$")
_LIM_GT = re.compile(r"^([SC])\s*>\s*([+±-]?\d+(?:\.\d+)?)$")
BIG = Decimal("99")


def parse_limitation(raw, which):
    """'S≤-4.00' / 'S≤±4.00' / 'S≤+4.00' → (min, max, gt) on absolute values.
    '-4.00≤S≤-8.00' (either order) → (4, 8, False). 'C>-2.00' → (2, 99, True).
    Raises ValueError."""
    s = text(raw).replace(" ", "")
    m = _LIM_RANGE.match(s)
    if m and m.group(2) == which:
        a, b = sorted([_num(m.group(1)), _num(m.group(3))])
        return a, b, False
    m = _LIM_LE.match(s)
    if m and m.group(1) == which:
        return Decimal("0"), _num(m.group(3)), False
    m = _LIM_GT.match(s)
    if m and m.group(1) == which:
        return _num(m.group(2)), BIG, True
    raise ValueError(f'cannot read Limitation {which} "{text(raw)}"')


_STEEP = re.compile(r"^(\d+(?:\.\d+)?)\s*D?\s*~\s*(\d+(?:\.\d+)?|above)\s*D?$", re.I)


def parse_steep(raw):
    s = text(raw)
    m = _STEEP.match(s)
    if not m:
        return None
    lo = Decimal(m.group(1))
    hi = BIG if m.group(2).lower() == "above" else Decimal(m.group(2))
    return lo, hi


_FREE = re.compile(r"free\s+upgrade\s+to\s+(?:index\s+)?(\d\.\d+)", re.I)
_IF_NA = re.compile(r"^recommended\s+when\s+(?:index\s+)?(\d\.\d+)\s+(?:is\s+)?not\s+available$", re.I)


def parse_label(raw):
    """→ (label, upgrade_to) or raises ValueError."""
    s = text(raw)
    low = s.lower()
    m = _FREE.search(s)
    if m:
        return C.LABEL_FREE_UPGRADE, Decimal(m.group(1)).quantize(CENTS)
    m = _IF_NA.match(s)
    if m:
        return C.LABEL_RECOMMENDED_IF_UNAVAILABLE, Decimal(m.group(1)).quantize(CENTS)
    if low == "recommended":
        return C.LABEL_RECOMMENDED, None
    if low == "available":
        return C.LABEL_AVAILABLE, None
    raise ValueError(f'unknown Recommendation "{s}" (expected Recommended / Available / Free Upgrade to 1.56 / '
                     'Recommended when 1.74 not available)')


def parse_depths(raw):
    s = text(raw).lower()
    if s in ("", "n", "none"):
        return []
    out = set()
    for part in re.split(r"[,;/]", s):
        part = part.strip().replace(" ", "")
        if not part:
            continue
        n = number(part.rstrip("%"))
        if n is None:
            raise ValueError(f'cannot read Depth "{text(raw)}"')
        if n <= 1 and "%" not in part:
            n = n * 100
        out.add(int(n))
    return sorted(out)


def norm_key(raw):
    return text(raw).lower()


# ── overrides ────────────────────────────────────────────────────────────────

def _apply_overrides(rows_by_sheet, overrides, result):
    """overrides: [{"cell": "Premium Lens!D649", "from": 1.56, "to": 1.5, "source": "..."}].
    `from` must match the file (else error: the file changed, review the
    override). If the file already has `to`, warn that the override can go."""
    for o in overrides or []:
        ref = str(o.get("cell", ""))
        if "!" not in ref:
            result.problems.append(Problem("error", "(overrides)", ref, 'override "cell" must look like "Sheet!D649"'))
            continue
        sheet, addr = ref.rsplit("!", 1)
        rows = rows_by_sheet.get(sheet)
        m = re.fullmatch(r"([A-Z]+)(\d+)", addr.strip().upper())
        if rows is None or not m:
            result.problems.append(Problem("error", "(overrides)", ref, "override points at a sheet/cell that does not exist"))
            continue
        c = column_index_from_string(m.group(1)) - 1
        r = int(m.group(2)) - 1
        while len(rows) <= r:
            rows.append([])
        row = rows[r]
        while len(row) <= c:
            row.append(None)
        current = row[c]
        want_from, want_to = o.get("from"), o.get("to")
        same = lambda a, b: (number(a) is not None and number(b) is not None and number(a) == number(b)) or text(a) == text(b)  # noqa: E731
        if same(current, want_to):
            result.problems.append(Problem(
                "warning", sheet, addr, f'override not needed any more: the file already has "{text(want_to)}" '
                                        f'(remove it from the overrides file). Source: {o.get("source", "")}'))
            continue
        if not same(current, want_from):
            result.problems.append(Problem(
                "error", sheet, addr, f'override expects "{text(want_from)}" here but the file has "{text(current)}". '
                                      "The file changed — review the override."))
            continue
        row[c] = want_to
        result.overrides_applied.append({**o, "applied": True})


# ── parsing ──────────────────────────────────────────────────────────────────

def parse_workbook(fileobjs, sheet_to_line, cfg=None, overrides=None):
    """fileobjs: one file object or a list of them (the v3 price comes as two
    files, one sheet each). sheet_to_line: {"economic final": "economic", ...}
    (lower-case sheet names). Overrides address cells as "Sheet!A1" across
    all files."""
    cfg = cfg or C.defaults()
    result = ParseResult()
    if not isinstance(fileobjs, (list, tuple)):
        fileobjs = [fileobjs]
    rows_by_sheet = {}
    for fileobj in fileobjs:
        try:
            wb = openpyxl.load_workbook(fileobj, read_only=True, data_only=True)
        except Exception:  # noqa: BLE001
            result.problems.append(Problem("error", "(file)", "", "not a readable .xlsx file"))
            return result
        for ws in wb.worksheets:
            if ws.title in rows_by_sheet:
                result.problems.append(Problem("error", ws.title, "", "the same sheet name appears in two files"))
                continue
            rows_by_sheet[ws.title] = [list(r) for r in ws.iter_rows(values_only=True)]
        wb.close()
    _apply_overrides(rows_by_sheet, overrides, result)

    for title, rows in rows_by_sheet.items():
        line = sheet_to_line.get(text(title).lower())
        if line is None:
            result.problems.append(Problem(
                "warning", title, "", "sheet ignored: no lens line is configured for it "
                                      "(admin → Lens lines: add one with this sheet name to sell it)"))
            continue
        result.sheets[title] = line
        _parse_sheet(title, line, rows, cfg, result)

    if not result.sheets:
        result.problems.append(Problem("error", "(file)", "", "no sheet matches a configured lens line"))

    seen = defaultdict(list)
    for b in result.blocks:
        seen[b.key].append(b)
    for key, dup in seen.items():
        if len(dup) > 1:
            rows = ", ".join(f"row {b.source_row}" for b in dup)
            result.problems.append(Problem(
                "error", dup[0].sheet, f"D{dup[1].source_row + 1}",
                f"the same lens is defined more than once ({rows}): {dup[0].label()}. "
                "Each product (prescription type, lens type, color, depth, coating) may list an index once."))
    if result.ok:
        _quality_warnings(result, cfg)
    return result


def _is_header(row):
    labels = {text(v).lower() for v in row[:40] if v is not None}
    return ("sphere/cylinder" in labels or "shpere/cylinder" in labels) and "prescription type" in labels


def _parse_sheet(sheet, line, rows, cfg, result):
    headers = [i + 1 for i, r in enumerate(rows) if r and _is_header(r)]
    if not headers:
        result.problems.append(Problem("error", sheet, "A1", "no block header rows (… | Prescription Type | … | Sphere/Cylinder | cylinders) found"))
        return
    position = 0
    for n, h in enumerate(headers):
        end = headers[n + 1] - 1 if n + 1 < len(headers) else len(rows)
        if _is_v3_header(rows[h - 1]):
            for block in _parse_rows_v3(sheet, line, rows, h, end, cfg, result, position):
                result.blocks.append(block)
                position += 1
            continue
        block = _parse_block(sheet, line, rows, h, end, cfg, result, position)
        if block is not None:
            result.blocks.append(block)
            position += 1


def _cell(rows, r, c):
    if r - 1 >= len(rows):
        return None
    row = rows[r - 1]
    return row[c - 1] if c - 1 < len(row) else None


def _read_header(sheet, rows, h, result):
    cols = {}
    sphere_col = None
    blank_cols = []
    for c in range(1, 41):
        label = text(_cell(rows, h, c)).lower()
        if not label:
            blank_cols.append(c)
            continue
        f = COLUMN_ALIASES.get(label)
        if f is None:
            result.problems.append(Problem("error", sheet, f"{get_column_letter(c)}{h}", f'unknown column header "{text(_cell(rows, h, c))}"'))
            continue
        if f in cols:
            result.problems.append(Problem("error", sheet, f"{get_column_letter(c)}{h}", f'column "{label}" appears twice'))
            continue
        cols[f] = c
        if f == "sphere":
            sphere_col = c
            break
    if sphere_col is None:
        result.problems.append(Problem("error", sheet, f"A{h}", 'header row has no "Sphere/Cylinder" column'))
        return None
    # The label column sometimes has no header text (9 blocks in price_v2):
    # accept a blank header right after Index.
    if "label" not in cols and "index" in cols and (cols["index"] + 1) in blank_cols:
        cols["label"] = cols["index"] + 1
    for f in REQUIRED:
        if f not in cols:
            result.problems.append(Problem("error", sheet, f"A{h}", f'header row is missing the "{f}" column'))
            return None
    return cols


def _parse_block(sheet, line, rows, h, end, cfg, result, position):
    def err(cell, msg):
        result.problems.append(Problem("error", sheet, cell, msg))

    def warn(cell, msg):
        result.problems.append(Problem("warning", sheet, cell, msg))

    n_before = len(result.errors)
    cols = _read_header(sheet, rows, h, result)
    if cols is None:
        return None
    ref = lambda f, r: f"{get_column_letter(cols[f])}{r}"   # noqa: E731
    sphere_col = cols["sphere"]

    cyl_cols = []
    c = sphere_col + 1
    while text(_cell(rows, h, c)) != "":
        p = power(_cell(rows, h, c))
        if p is None:
            err(f"{get_column_letter(c)}{h}", f'cylinder header must be "Plano" or a number, not "{text(_cell(rows, h, c))}"')
        else:
            cyl_cols.append((c, p))
        c += 1

    def first(f):
        if f not in cols:
            return "", 0
        for r in range(h + 1, end + 1):
            v = text(_cell(rows, r, cols[f]))
            if v:
                return v, r
        return "", 0

    rx_raw, rx_row = first("rx_type")
    has_prices = any(number(_cell(rows, r, cc)) is not None
                     for r in range(h + 1, end + 1) for cc, _ in cyl_cols)
    if not rx_raw:
        notes = [text(_cell(rows, r, cc)) for r in range(h + 1, end + 1) for cc in range(1, sphere_col)
                 if text(_cell(rows, r, cc))]
        if has_prices:
            err(f"A{h + 1}", "block has prices but no Prescription Type")
        else:
            warn(f"A{h}", "header without a product (note-only block) ignored"
                          + (f': "{notes[0][:80]}"' if notes else ""))
        return None

    b = ParsedBlock(line=line, sheet=sheet, source_row=h, position=position)
    lens_raw = first("lens_type")[0]
    color_raw = first("color")[0] if "color" in cols else "N"
    depth_raw = first("depth")[0] if "depth" in cols else "N"
    coating_raw = first("coating")[0] if "coating" in cols else "N"
    b.raw = {"rx_type": rx_raw, "lens_type": lens_raw, "color": color_raw,
             "depth": depth_raw, "coating": coating_raw}
    b.material = first("material")[0]
    b.rationale = first("rationale")[0]

    b.rx_type = cfg["rx_types"].get(norm_key(rx_raw), "")
    if not b.rx_type:
        err(ref("rx_type", rx_row), f'unknown Prescription Type "{rx_raw}"')
    b.lens_type = cfg["lens_types"].get(norm_key(lens_raw), "")
    if not b.lens_type:
        err(ref("lens_type", h + 1), f'unknown Lens Type "{lens_raw}"')
    if not color_raw:
        err(ref("color", h + 1), "Color is empty (write N for no tint)")
    else:
        key = norm_key(color_raw)
        if key not in cfg["color_groups"]:
            err(ref("color", h + 1), f'unknown Color "{color_raw}": add it to the colour groups in the settings')
        b.color_group = key
        b.colors = list(cfg["color_groups"].get(key, []))
        b.is_generic_color = key in cfg["generic_color_groups"]
    try:
        b.depths = parse_depths(depth_raw)
    except ValueError as exc:
        err(ref("depth", h + 1) if "depth" in cols else f"A{h}", str(exc))
    b.coating = cfg["coatings"].get(norm_key(coating_raw or "N"), "")
    if not b.coating:
        err(ref("coating", h + 1), f'unknown Coating "{coating_raw}"')

    idx_raw, idx_row = first("index")
    idx = number(idx_raw)
    if idx is None or not (Decimal("1") <= idx < Decimal("2")):
        err(ref("index", idx_row or h + 1), f'Index must be a number like 1.56, not "{idx_raw}"')
    else:
        b.lens_index = idx.quantize(CENTS, rounding=ROUND_HALF_UP)

    # sub-rows: any row with a Limitation; other texts are notes
    notes = []
    for r in range(h + 1, end + 1):
        steep_raw = text(_cell(rows, r, cols["steep"]))
        ls_raw = text(_cell(rows, r, cols["lim_s"]))
        lc_raw = text(_cell(rows, r, cols["lim_c"]))
        lab_raw = text(_cell(rows, r, cols["label"])) if "label" in cols else ""
        if not (ls_raw or lc_raw):
            for f in ("steep", "label", "lens_type", "index", "rationale"):
                if f in cols and r != h + 1:
                    v = text(_cell(rows, r, cols[f]))
                    if v and f in ("steep", "label", "lens_type"):
                        notes.append(v)
            continue
        if r != h + 1:
            ridx = number(_cell(rows, r, cols["index"]))
            if ridx is not None and b.lens_index and ridx.quantize(CENTS) != b.lens_index:
                err(ref("index", r), f"sub-row index {ridx} differs from the block index {b.lens_index}")
        steep = parse_steep(steep_raw)
        if steep is None:
            err(ref("steep", r), f'cannot read Steep Meridian "{steep_raw}" (expected like "2.25 ~ 4.00 D")')
            continue
        try:
            s_min, s_max, s_gt = parse_limitation(ls_raw, "S")
            c_min, c_max, c_gt = parse_limitation(lc_raw, "C")
            if s_gt:
                raise ValueError(f'"S>" limitations are not supported: "{ls_raw}"')
            label, upgrade_to = parse_label(lab_raw) if lab_raw else (None, None)
        except ValueError as exc:
            err(f"A{r}", str(exc))
            continue
        if label is None:
            err(ref("label", r) if "label" in cols else f"A{r}", "Recommendation is empty")
            continue
        b.rows.append(SubRow(steep[0], steep[1], s_min, s_max, c_min, c_max, c_gt, label, upgrade_to,
                             raw={"steep": steep_raw, "lim_s": ls_raw, "lim_c": lc_raw, "label": lab_raw}, row=r))
    b.notes = "; ".join(dict.fromkeys(notes))
    if not b.rows and len(result.errors) == n_before:
        err(f"A{h + 1}", "block has no Steep Meridian / Limitation row")

    # grid
    seen_s = {}
    for r in range(h + 1, end + 1):
        label = _cell(rows, r, sphere_col)
        if text(label) == "":
            if any(number(_cell(rows, r, cc)) is not None for cc, _ in cyl_cols):
                err(f"{get_column_letter(sphere_col)}{r}", "row has prices but no sphere power")
            continue
        s = power(label)
        if s is None:
            err(f"{get_column_letter(sphere_col)}{r}", f'sphere must be "Plano" or a number, not "{text(label)}"')
            continue
        if s in seen_s:
            err(f"{get_column_letter(sphere_col)}{r}", f"sphere {s} listed twice (also row {seen_s[s]})")
            continue
        seen_s[s] = r
        for cc, cyl in cyl_cols:
            v = _cell(rows, r, cc)
            cref = f"{get_column_letter(cc)}{r}"
            t = text(v)
            if t == "":
                warn(cref, "blank price cell treated as N (not available)")
                continue
            if t.upper() == "N":
                continue
            p = number(v)
            if p is None:
                err(cref, f'price must be a number or N, not "{t}"')
            elif p <= 0 or p > MAX_PRICE:
                err(cref, f"price {p} out of range")
            else:
                b.grid[(s, cyl)] = p.quantize(CENTS, rounding=ROUND_HALF_UP)
                b.refs[(s, cyl)] = cref
    return b


# ── v3 layout (boss files 2026-11-29) ───────────────────────────────────────
#
#   header   Steep Meridian | Limitation A | Limitation B | Limitation C | Index |
#            Recommendation (sometimes blank / "Recommended") | Rationale |
#            Prescription Type | Lens Type | Color | Depth (once "Coating Main") |
#            Coating | Material | Sphere/Cylinder | Plano ~ -2.00 | -2.25 ~ -4.00 | -4.25 ~ -6.00
#   rows     every row is complete: one index, one steep-meridian range, its
#            limitations (A = sphere, B = cylinder, C = ADD), label, rationale,
#            product, the index's sphere range and one price (or N) per
#            cylinder band. Several rows of one index differ in range/label.
#            A header may carry several indexes (Premium) and, rarely, rows
#            of slightly different colour groups (P!22-24).
#
# Limitations are absolute values (boss deck slide 34). Special forms:
#   "If S is position, S≤+8.00 and C≤-4.00"   limits that apply when S' > 0
#   "C=0.00"                                   no cylinder
#   "s=-0.25" + "C=-0.25" + D "=P.."            stock-lens row (E!99-109): the
#        25-degree rule (boss 2026-11-29) — config stock_quarter_rule.

# Two header spellings exist in the v3 files: "Limitation A | B | C" (C = ADD)
# and, in some bifocal / progressive blocks (E!168 …), "Limitation S | C | ADD".
V3_ALIASES = {"limitation a": "lim_s", "limitation b": "lim_c", "limitation s": "lim_s",
              "limitation add": "add"}

_PLUS_ONLY = re.compile(
    r"^if\s*s\s*is\s*posi\w*,?\s*s\s*(?:≤|<=)\s*\+?(\d+(?:\.\d+)?)\s*and\s*c\s*(?:≤|<=)\s*[-+±]?(\d+(?:\.\d+)?)$",
    re.I)
_EQ = re.compile(r"^([SC])\s*=\s*([+±-]?\d*(?:\.\d+)?)$", re.I)
_ADD = re.compile(r"^(\d+(?:\.\d+)?)\s*(?:≤|<=)\s*ADD\s*(?:≤|<=)\s*\+?(\d+(?:\.\d+)?)$", re.I)
_RANGE = re.compile(r"^(plano|[+±-]?\d+(?:\.\d+)?)\s*~\s*(plano|[+±-]?\d+(?:\.\d+)?)$", re.I)


def _is_v3_header(row):
    labels = [text(v).lower() for v in row[:40]]
    if "limitation a" in labels or "limitation add" in labels:
        return True
    try:
        i = labels.index("sphere/cylinder")
    except ValueError:
        return False
    return i + 1 < len(labels) and "~" in labels[i + 1]


def parse_power_range(raw):
    """'Plano ~ -6.00' / '±1.00 ~ ±11.00' / 'Plano ~ +4.00' / '-2.25 ~ -4.00'
    → (|lo|, |hi|, sign) with sign "-", "+", "±" or "" (plano only)."""
    m = _RANGE.match(text(raw))
    if not m:
        raise ValueError(f'cannot read range "{text(raw)}" (expected like "Plano ~ -6.00")')
    signs = set()
    vals = []
    for part in (m.group(1), m.group(2)):
        if part.lower() == "plano":
            vals.append(Decimal("0.00"))
            continue
        if part[0] in "+-±":
            signs.add(part[0])
        vals.append(_num(part).quantize(CENTS))
    lo, hi = sorted(vals)
    if len(signs) > 1:
        raise ValueError(f'mixed signs in range "{text(raw)}"')
    return lo, hi, (signs.pop() if signs else "")


def _lim_v3(raw, which):
    """→ dict of the parsed Limitation A (S) / B (C) cell."""
    t = text(raw)
    if not t:
        return {}
    m = _PLUS_ONLY.match(t)
    if m and which == "S":
        return {"plus_only": {"s_max": Decimal(m.group(1)).quantize(CENTS),
                              "c_max": Decimal(m.group(2)).quantize(CENTS)}}
    m = _EQ.match(t.replace(" ", ""))
    if m and m.group(1).upper() == which:
        v = _num(m.group(2)).quantize(CENTS)
        if v == Decimal("0.25"):
            return {"stock": True}
        return {"min": v, "max": v, "gt": False}
    lo, hi, gt = parse_limitation(t, which)
    return {"min": lo, "max": hi, "gt": gt}


def _parse_rows_v3(sheet, line, rows, h, end, cfg, result, position):
    def err(cell, msg):
        result.problems.append(Problem("error", sheet, cell, msg))

    def warn(cell, msg):
        result.problems.append(Problem("warning", sheet, cell, msg))

    cols = {}
    blank_cols = []
    sphere_col = None
    header = {text(_cell(rows, h, c)).lower() for c in range(1, 41)}
    lim_c_means = "add" if ("limitation a" in header or "limitation b" in header) else "lim_c"
    for c in range(1, 41):
        label = text(_cell(rows, h, c)).lower()
        if not label:
            blank_cols.append(c)
            continue
        f = lim_c_means if label == "limitation c" else (V3_ALIASES.get(label) or COLUMN_ALIASES.get(label))
        if f is None:
            err(f"{get_column_letter(c)}{h}", f'unknown column header "{text(_cell(rows, h, c))}"')
            continue
        if f in cols:
            err(f"{get_column_letter(c)}{h}", f'column "{label}" appears twice')
            continue
        cols[f] = c
        if f == "sphere":
            sphere_col = c
            break
    if "label" not in cols and "index" in cols and (cols["index"] + 1) in blank_cols:
        cols["label"] = cols["index"] + 1      # E!F15, F32, F93, F115 have no header text
    if "add" not in cols and "lim_c" in cols and (cols["lim_c"] + 1) in blank_cols:
        cols["add"] = cols["lim_c"] + 1        # E!D248, D251 have no header text
    for f in ("steep", "lim_s", "lim_c", "add", "index", "label", "rx_type", "lens_type", "color",
              "depth", "coating", "material", "sphere"):
        if f not in cols:
            err(f"A{h}", f'header row is missing the "{f}" column')
            return []
    bands = []
    c = sphere_col + 1
    while text(_cell(rows, h, c)) != "":
        try:
            lo, hi, _ = parse_power_range(_cell(rows, h, c))
            bands.append((c, lo, hi))
        except ValueError as exc:
            err(f"{get_column_letter(c)}{h}", f"cylinder header: {exc}")
        c += 1
    if not bands:
        err(f"A{h}", "header row has no cylinder columns after Sphere/Cylinder")
        return []

    ref = lambda f, r: f"{get_column_letter(cols[f])}{r}"   # noqa: E731
    val = lambda f, r: text(_cell(rows, r, cols[f]))        # noqa: E731
    groups = {}            # key → ParsedBlock (in row order)
    for r in range(h + 1, end + 1):
        if not any(text(_cell(rows, r, cc)) for cc in range(1, bands[-1][0] + 1)):
            continue
        n_before = len(result.errors)
        rx_raw, lens_raw, color_raw = val("rx_type", r), val("lens_type", r), val("color", r)
        depth_raw, coating_raw, idx_raw = val("depth", r), val("coating", r), val("index", r)
        rx_type = cfg["rx_types"].get(norm_key(rx_raw), "")
        if not rx_type:
            err(ref("rx_type", r), f'unknown Prescription Type "{rx_raw}"')
        lens_type = cfg["lens_types"].get(norm_key(lens_raw), "")
        if not lens_type:
            err(ref("lens_type", r), f'unknown Lens Type "{lens_raw}"')
        coating = cfg["coatings"].get(norm_key(coating_raw or "N"), "")
        if not coating:
            err(ref("coating", r), f'unknown Coating "{coating_raw}"')
        color_key = norm_key(color_raw)
        colors = None
        if not color_raw:
            err(ref("color", r), "Color is empty (write N for no tint)")
        else:
            by_coat = cfg.get("color_groups_by_coating", {}).get(f"{color_key}|{coating}")
            colors = by_coat if by_coat is not None else cfg["color_groups"].get(color_key)
            if colors is None:
                err(ref("color", r), f'unknown Color "{color_raw}": add it to the colour groups in the settings')
        try:
            depths = parse_depths(depth_raw)
        except ValueError as exc:
            err(ref("depth", r), str(exc))
            depths = []
        idx = number(idx_raw)
        if idx is None or not (Decimal("1") <= idx < Decimal("2")):
            err(ref("index", r), f'Index must be a number like 1.56, not "{idx_raw}"')
            continue
        idx = idx.quantize(CENTS, rounding=ROUND_HALF_UP)

        steep = parse_steep(val("steep", r))
        if steep is None:
            err(ref("steep", r), f'cannot read Steep Meridian "{val("steep", r)}" (expected like "2.25 ~ 4.00 D")')
        try:
            ls = _lim_v3(_cell(rows, r, cols["lim_s"]), "S")
        except ValueError as exc:
            err(ref("lim_s", r), str(exc))
            ls = {}
        try:
            lc = _lim_v3(_cell(rows, r, cols["lim_c"]), "C")
        except ValueError as exc:
            err(ref("lim_c", r), str(exc))
            lc = {}
        stock = bool(ls.get("stock") and lc.get("stock"))
        if bool(ls.get("stock")) != bool(lc.get("stock")):
            err(f"A{r}", 'stock-lens note needs both "s=-0.25" (Limitation A) and "C=-0.25" (Limitation B)')
        add_raw = _cell(rows, r, cols["add"])
        add_min = add_max = None
        stock_ref = None
        if text(add_raw):
            m = _ADD.match(text(add_raw).replace(" ", ""))
            if m:
                add_min, add_max = Decimal(m.group(1)).quantize(CENTS), Decimal(m.group(2)).quantize(CENTS)
            elif stock and number(add_raw) is not None:
                stock_ref = number(add_raw)      # D99 "=P99": the price the note points at
            else:
                err(ref("add", r), f'cannot read Limitation C (ADD) "{text(add_raw)}" (expected like "1.00≤ADD≤3.50")')
        lab_raw = val("label", r)
        try:
            label, extra = parse_label(lab_raw) if lab_raw else (None, None)
        except ValueError as exc:
            err(ref("label", r), str(exc))
            label, extra = None, None
        if label is None and len(result.errors) == n_before:
            err(ref("label", r), "Recommendation is empty")
        try:
            sph_lo, sph_hi, sph_sign = parse_power_range(_cell(rows, r, sphere_col))
        except ValueError as exc:
            err(f"{get_column_letter(sphere_col)}{r}", f"Sphere/Cylinder: {exc}")
            sph_lo = sph_hi = None
            sph_sign = ""
        prices = []
        for cc, lo, hi in bands:
            v = _cell(rows, r, cc)
            t = text(v)
            cref = f"{get_column_letter(cc)}{r}"
            if t == "" or t.upper() == "N":
                if t == "":
                    warn(cref, "blank price cell treated as N (not available)")
                prices.append((lo, hi, None))
                continue
            p = number(v)
            if p is None:
                err(cref, f'price must be a number or N, not "{t}"')
                prices.append((lo, hi, None))
            elif p <= 0 or p > MAX_PRICE:
                err(cref, f"price {p} out of range")
                prices.append((lo, hi, None))
            else:
                prices.append((lo, hi, p.quantize(CENTS, rounding=ROUND_HALF_UP)))
        if len(result.errors) != n_before:
            continue
        if all(p is None for _, _, p in prices):
            warn(f"A{r}", f"row has no price in any cylinder band (index {idx}): it is never sold")
        if stock:
            to = prices[1][2] if len(prices) > 1 else None
            if stock_ref is not None and to is not None and stock_ref.quantize(CENTS) != to:
                warn(ref("add", r), f"stock-lens note points at {stock_ref} but the next cylinder band costs {to}")
            warn(f"A{r}", "stock-lens row (80% gray/brown): an eye with a 0.25 sphere or cylinder pays the "
                          f"next cylinder band ({prices[0][2]} → {to}), boss 2026-11-29 (config stock_quarter_rule)")

        sub = SubRow(
            steep_min=steep[0], steep_max=steep[1],
            s_min=ls.get("min", Decimal("0")), s_max=ls.get("max", BIG),
            c_min=lc.get("min", Decimal("0")), c_max=lc.get("max", BIG), c_gt=lc.get("gt", False),
            label=label, upgrade_to=extra if label == C.LABEL_FREE_UPGRADE else None,
            raw={"steep": val("steep", r), "lim_s": val("lim_s", r), "lim_c": val("lim_c", r),
                 "add": text(add_raw), "label": lab_raw},
            row=r, rationale=text(_cell(rows, r, cols["rationale"])) if "rationale" in cols else "",
            sph_lo=sph_lo, sph_hi=sph_hi, sph_sign=sph_sign, bands=prices,
            plus_only=ls.get("plus_only"), add_min=add_min, add_max=add_max, stock_quarter=stock,
            if_unavailable=extra if label == C.LABEL_RECOMMENDED_IF_UNAVAILABLE else None)

        key = (rx_type, lens_type, color_key, ",".join(str(d) for d in depths), coating, idx)
        b = groups.get(key)
        if b is None:
            b = ParsedBlock(line=line, sheet=sheet, source_row=r, position=position + len(groups))
            b.rx_type, b.lens_type, b.coating, b.lens_index = rx_type, lens_type, coating, idx
            b.color_group = color_key
            b.colors = list(colors or [])
            b.is_generic_color = color_key in cfg["generic_color_groups"]
            b.depths = depths
            b.material = val("material", r)
            b.raw = {"rx_type": rx_raw, "lens_type": lens_raw, "color": color_raw,
                     "depth": depth_raw, "coating": coating_raw, "layout": "v3", "header_row": h}
            groups[key] = b
        elif val("material", r) and b.material and val("material", r) != b.material:
            warn(ref("material", r), f'material "{val("material", r)}" differs from row {b.source_row} '
                                     f'("{b.material}") for the same index')
        if not b.material and val("material", r):
            b.material = val("material", r)
        b.rows.append(sub)
    out = []
    for b in groups.values():
        rec = next((x for x in b.rows if x.label in (C.LABEL_RECOMMENDED, C.LABEL_FREE_UPGRADE)), None)
        b.rationale = (rec or b.rows[0]).rationale
        for x in b.rows:
            for lo, hi, p in x.bands:
                if p is not None:
                    k = (f"{x.sph_sign}{x.sph_lo}~{x.sph_hi}", f"{lo}~{hi}")
                    b.grid.setdefault(k, p)
                    b.refs.setdefault(k, f"row {x.row}")
        out.append(b)
    return out


def limitation_ok(block, s, c):
    return any(r.limitation_ok(s, c) for r in block.rows)


def _is_v3_block(b):
    return any(r.is_v3 for r in b.rows)


def _first_price(b):
    for r in b.rows:
        if r.label in (C.LABEL_RECOMMENDED, C.LABEL_FREE_UPGRADE) and r.bands and r.bands[0][2] is not None:
            return r.bands[0][2]
    return next((r.bands[0][2] for r in b.rows if r.bands and r.bands[0][2] is not None), None)


def _v3_warnings(result, cfg):
    """Checks that point at likely typos for the boss to confirm; never errors."""
    blocks = [b for b in result.blocks if _is_v3_block(b)]
    # 1) same line / table / index: 1.50 sold as "Free Upgrade" in some products, as itself in others
    fu = defaultdict(lambda: {"fu": [], "own": []})
    for b in blocks:
        if b.lens_index != Decimal("1.50"):
            continue
        kind = "fu" if any(r.label == C.LABEL_FREE_UPGRADE for r in b.rows) else "own"
        fu[(b.sheet, b.rx_type)][kind].append(b.source_row)
    for (sh, rx), d in fu.items():
        if d["fu"] and d["own"]:
            result.problems.append(Problem(
                "warning", sh, f"F{d['own'][0]}",
                f"{rx} index 1.50: rows {d['fu']} say Free Upgrade to 1.56 but rows {d['own']} sell 1.50 itself"))
    # 2) a photochromic / tinted lens cheaper than Clear (same line, table, index, coating, first band)
    clear = {(b.sheet, b.rx_type, b.coating, b.lens_index): b for b in blocks if b.lens_type == "CLEAR"}
    for b in blocks:
        if b.lens_type == "CLEAR":
            continue
        c = clear.get((b.sheet, b.rx_type, b.coating if b.coating in ("N", "BLUE") else "N", b.lens_index))
        pb, pc = _first_price(b), _first_price(c) if c else None
        if pb is not None and pc is not None and pb < pc:
            result.problems.append(Problem(
                "warning", b.sheet, f"O{b.source_row}",
                f"{b.rx_type} {b.lens_type} {b.color_group} index {b.lens_index} costs {pb}, "
                f"less than Clear ({pc}, row {c.source_row})"))


def _quality_warnings(result, cfg):
    _v3_warnings(result, cfg)
    for b in result.blocks:
        if _is_v3_block(b):
            continue
        outside = [k for k in b.grid if not limitation_ok(b, *k)]
        if outside:
            result.problems.append(Problem(
                "warning", b.sheet, f"A{b.source_row}",
                f"{len(outside)} priced cell(s) are outside the Limitation and are not sold while the "
                f"Limitation switch is on ({b.label()})"))
        if b.grid:
            ss = sorted({s for s, _ in b.grid} | {s for s, _ in b.refs})
            cs = sorted({c for _, c in b.grid})
            smax, cmax = max(ss), max(cs)
            missing = 0
            step = Decimal("0.25")
            s = Decimal("0")
            while s <= smax:
                c = Decimal("0")
                while c <= cmax:
                    if (s.quantize(CENTS), c.quantize(CENTS)) not in b.grid and limitation_ok(b, s, c):
                        missing += 1
                    c += step
                s += step
            if missing:
                result.problems.append(Problem(
                    "warning", b.sheet, f"A{b.source_row}",
                    f"{missing} power(s) inside the Limitation have no price (N) — possibly a missing price ({b.label()})"))
