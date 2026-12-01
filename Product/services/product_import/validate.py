"""Type-check every cell and group the rows by model.

No database access here (plan.py compares with the database).
"""
import re
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Dict, List

from .issues import Issues
from .parse import Row, Sheet
from .schema import (BOOL, BY_KEY, CHOICE, DECIMAL, INT, MODEL_COLUMNS, SKU_COLUMNS, TAGS,
                     TEXT, Column)

_TRUE = {'true', '1', 'yes', 'y', 't', '是', 'on'}
_FALSE = {'false', '0', 'no', 'n', 'f', '否', 'off'}


def split_tags(text):
    """'Rectangle; TR90(PC,Ultem)' -> ['Rectangle', 'TR90(PC,Ultem)'].

    Semicolons separate tags. Old sheets used commas, so without any
    semicolon the text is split on commas that are not inside brackets
    (TR90(PC,Ultem) stays one tag).
    """
    if not text:
        return []
    text = text.replace('；', ';')
    if ';' in text:
        parts = text.split(';')
    else:
        parts, depth, buf = [], 0, ''
        for ch in text:
            depth += ch in '(（'
            depth -= ch in ')）'
            if ch in ',，' and depth <= 0:
                parts.append(buf)
                buf = ''
            else:
                buf += ch
        parts.append(buf)
    out = []
    for p in parts:
        p = p.strip()
        if p and p not in out:
            out.append(p)
    return out


def convert(col: Column, raw, issues: Issues, row: int):
    """Raw cell text -> typed value; None when empty or invalid (issue added)."""
    if raw is None:
        return None
    try:
        if col.kind == TEXT:
            if col.max_length and len(raw) > col.max_length:
                issues.error(row, col.key, raw, f'太长：{len(raw)} 字符，最多 {col.max_length}')
                return None
            return raw
        if col.kind in (INT, DECIMAL):
            try:
                num = Decimal(raw.replace(',', ''))
            except InvalidOperation:
                issues.error(row, col.key, raw, '不是数字')
                return None
            if col.kind == INT and num != num.to_integral_value():
                issues.error(row, col.key, raw, '应为整数')
                return None
            if col.min_value is not None and num < col.min_value or \
                    col.max_value is not None and num > col.max_value:
                issues.error(row, col.key, raw, f'超出范围 {col.min_value}–{col.max_value}')
                return None
            if col.kind == INT:
                return int(num)
            if num.as_tuple().exponent < -2:
                issues.error(row, col.key, raw, '最多两位小数')
                return None
            return num.quantize(Decimal('0.01'))
        if col.kind == BOOL:
            low = raw.lower()
            if low in _TRUE:
                return True
            if low in _FALSE:
                return False
            issues.error(row, col.key, raw, '应为 TRUE 或 FALSE')
            return None
        if col.kind == CHOICE:
            for choice in col.choices:
                if raw.lower() == choice.lower():
                    return choice
            issues.error(row, col.key, raw, f'不是允许的值：{" / ".join(col.choices)}')
            return None
        if col.kind == TAGS:
            return tuple(split_tags(raw))
    except Exception as exc:  # noqa: BLE001 - report, never crash the check
        issues.error(row, col.key, raw, f'无法解析：{exc}')
    return None


@dataclass
class SkuRow:
    row: int
    sku: str
    values: Dict[str, object]       # sku-level column key -> typed value (None = empty)


@dataclass
class ModelGroup:
    model_number: str
    first_row: int
    values: Dict[str, object]       # model-level column key -> chosen value (None = empty)
    skus: List[SkuRow] = field(default_factory=list)


@dataclass
class Conflict:
    model_number: str
    column: str
    chosen: str
    values: str                     # "row 14=Unisex; row 15=Female"


@dataclass
class Validated:
    models: 'OrderedDict[str, ModelGroup]'
    conflicts: List[Conflict]


def _display(value):
    if isinstance(value, tuple):
        return '; '.join(value)
    return '' if value is None else str(value)


def validate(sheet: Sheet, issues: Issues) -> Validated:
    groups: 'OrderedDict[str, List[Row]]' = OrderedDict()
    seen_sku = {}
    for row in sheet.rows:
        model = row.values.get('model_number')
        sku = row.values.get('sku')
        if not model:
            issues.error(row.number, 'model_number', None, '型号为空')
            continue
        if not sku:
            issues.error(row.number, 'sku', None, 'SKU 为空')
            continue
        for key in ('model_number', 'sku'):
            if len(row.values[key]) > BY_KEY[key].max_length:
                issues.error(row.number, key, row.values[key], f'太长，最多 {BY_KEY[key].max_length} 字符')
        if re.search(r'\s', sku):
            issues.error(row.number, 'sku', sku, 'SKU 里不能有空格')
        low = sku.lower()
        if low in seen_sku:
            issues.error(row.number, 'sku', sku, f'SKU 重复（第 {seen_sku[low]} 行已有）')
            continue
        seen_sku[low] = row.number
        if not sku.upper().startswith(model.upper() + '-'):
            issues.warning(row.number, 'sku', sku, f'SKU 不以型号 {model}- 开头')
        groups.setdefault(model, []).append(row)

    result = Validated(OrderedDict(), [])
    for model, rows in groups.items():
        values = {}
        for col in MODEL_COLUMNS:
            per_row = []
            for row in rows:
                if col.key not in row.values:
                    continue
                typed = convert(col, row.values[col.key], issues, row.number)
                if typed is not None:
                    per_row.append((row.number, typed))
            if not per_row:
                values[col.key] = None
                continue
            counts = Counter(v for _, v in per_row)
            if len(counts) > 1:
                top = max(counts.values())
                chosen = next(v for _, v in per_row if counts[v] == top)   # tie: first row
                detail = '; '.join(f'第{r}行={_display(v)}' for r, v in per_row)
                if col.key == 'description':
                    detail = '; '.join(f'第{r}行' for r, v in per_row if v != chosen) + ' 与其他行不同'
                issues.warning(rows[0].number, col.key, _display(chosen),
                               f'型号 {model} 各颜色的 {col.key} 不一致，取出现最多的值（{detail}）')
                result.conflicts.append(Conflict(model, col.key, _display(chosen), detail))
            else:
                chosen = per_row[0][1]
            values[col.key] = chosen

        lo, hi = values.get('lower_wearable_width'), values.get('upper_wearable_width')
        if lo is not None and hi is not None and lo > hi:
            issues.warning(rows[0].number, 'lower_wearable_width', lo, '适合脸宽下限大于上限')
        lo, hi = values.get('pd_lower_range'), values.get('pd_upper_range')
        if lo is not None and hi is not None and lo >= hi:
            issues.warning(rows[0].number, 'pd_lower_range', lo, '瞳距下限不小于上限')

        group = ModelGroup(model, rows[0].number, values)
        colours = {}
        for row in rows:
            sku_values = {}
            for col in SKU_COLUMNS:
                if col.key in row.values:
                    sku_values[col.key] = convert(col, row.values[col.key], issues, row.number)
                else:
                    sku_values[col.key] = None
            name = (sku_values.get('color_display_name') or '').lower()
            if name and name in colours:
                issues.warning(row.number, 'color_display_name', name,
                               f'同型号颜色名重复（第 {colours[name]} 行）')
            colours.setdefault(name, row.number)
            group.skus.append(SkuRow(row.number, row.values['sku'], sku_values))
        result.models[model] = group
    return result
