"""Import products from legacy Leoptique admin links (/sku/add?...).

Flow:
1. Parse one or more links (full URL any host, relative /sku/add?..., or bare
   query string) locally using urllib.parse. Never fetch the pasted link.
2. Group rows by sku_code, detect in-batch duplicates, match existing models
   and colours in the new database.
3. Download carousel_img and try_img strictly from
   https://cdn.leoptique.com/uploads/<validated-path> (no redirects, 20s
   timeout, max 10 MB, Pillow verification, try-on alpha required, white-bg
   detection via Part B detector) into the existing private staging directory.
4. Confirm page lets the superuser inspect old->new values, resolve required
   dropdowns (supplier, nose pad, gender, category, colour base, swatch), pick
   per-row actions (create / add_color / skip / replace_images / update), and
   inspect all unmapped/unknown legacy params.
5. Apply runs in a single atomic transaction and writes a ProductImportBatch
   with ProductImportBatchItem records so rollback_batch() undoes both new
   creations and image replacements.
"""
from dataclasses import dataclass, field
from decimal import Decimal, DecimalException, InvalidOperation
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit
import urllib.error
import urllib.request

from django.apps import apps
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction

from Product.admin_create import _COLOR_CODE_MAP
from Product.models import (
    ProductColorImg,
    ProductImage,
    ProductImportBatch,
    ProductImportBatchItem as Item,
    ProductInfo,
    ProductInstance,
    ProductTag,
)
from Product.utils import generate_unique_slug_batch

from . import images as img_checks
from . import staging
from .apply import _json, _safe
from .rollback import acquire_import_lock

CDN_UPLOADS_PREFIX = 'https://cdn.leoptique.com/uploads/'
MAX_LINES = 50
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGES_PER_ROW = 20
MAX_BATCH_STAGE_BYTES = 100 * 1024 * 1024
MAX_PAYLOAD_JSON_BYTES = 512 * 1024
MAX_LEGACY_PRICE = Decimal('999.99')
DOWNLOAD_TIMEOUT = 20
DOWNLOAD_DEADLINE_SECONDS = 30.0
BATCH_DOWNLOAD_DEADLINE_SECONDS = 180.0
DOWNLOAD_READ_CHUNK_BYTES = 8192
MODEL_MAX_LEN = ProductInfo._meta.get_field('model_number').max_length
SKU_MAX_LEN = ProductInstance._meta.get_field('sku').max_length
COLOR_DISPLAY_MAX_LEN = ProductInstance._meta.get_field('color_display_name').max_length

# Allowlisted Pillow image formats -> canonical extension & MIME type.
# Extensions and preview MIME types are ALWAYS derived from verified Pillow
# formats, never from untrusted URL paths.
ALLOWED_IMAGE_FORMATS = {
    'JPEG': ('.jpg', 'image/jpeg'),
    'PNG': ('.png', 'image/png'),
    'WEBP': ('.webp', 'image/webp'),
}
ALLOWED_EXT_MIME = {ext: mime for ext, mime in ALLOWED_IMAGE_FORMATS.values()}

_SAFE_REL_PATH_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9/_.-]*$')

LEGACY_CATEGORY_MAP = {
    '1': ProductInfo.CATEGORY_OPTICAL,
    '2': ProductInfo.CATEGORY_SUNGLASSES,
    '3': ProductInfo.CATEGORY_CLIPON,
}
LEGACY_CATEGORY_LABELS = {
    '1': '1（光学眼镜）',
    '2': '2（太阳镜）',
    '3': '3（套镜）',
}

LEGACY_GENDER_MAP = {
    '1': 'Unisex',
    '2': 'Male',
    '3': 'Female',
}
LEGACY_GENDER_LABELS = {
    '1': '1（男女通用 Unisex）',
    '2': '2（男 Male）',
    '3': '3（女 Female）',
    '4': '4（儿童 Kids — 新站无此选项）',
}

# Only pre-select nose pad when there is an obvious match (1->Standard, 4->Adjustable).
LEGACY_NOSEPAD_PREFILL = {
    '1': 'Standard',
    '4': 'Adjustable',
}
LEGACY_NOSEPAD_LABELS = {
    '1': '1（默认鼻托）',
    '2': '2（小鼻托）',
    '3': '3（大鼻托）',
    '4': '4（可调整鼻托）',
    '5': '5（可替换鼻托）',
}

LEGACY_RIM_MAP = {
    '1': 'Full-Rim',
    'full-rim': 'Full-Rim',
    'full rim': 'Full-Rim',
    '2': 'Semi-Rimless',
    'semi-rim': 'Semi-Rimless',
    'semi-rimless': 'Semi-Rimless',
    'semi rim': 'Semi-Rimless',
    '3': 'Rimless',
    'rimless': 'Rimless',
}

LEGACY_MATERIAL_MAP = {
    'acetate': 'Acetate',
    'metal': 'Metal(Alloy)',
    'tr90': 'TR90(PC,Ultem)',
    'ultem': 'TR90(PC,Ultem)',
    'titanium': 'Titanium(Alloy)',
    'mixed_materials': 'Mixed-Materials',
    'mixed-materials': 'Mixed-Materials',
    'mixed materials': 'Mixed-Materials',
}

VALID_LETTER_SIZES = {v for v, _ in ProductInfo._meta.get_field('letter_size').choices}
VALID_GENDERS = {v for v, _ in ProductInfo._meta.get_field('gender').choices}
VALID_NOSEPADS = {v for v, _ in ProductInfo._meta.get_field('nose_pad').choices}
VALID_FRAME_STYLES = {v for v, _ in ProductInfo._meta.get_field('frame_style').choices}
VALID_CATEGORIES = {v for v, _ in ProductInfo.CATEGORY_CHOICES}
VALID_COLOR_BASES = {v for v, _ in ProductInstance.COLOR_CHOICES}

# Keys explicitly consumed by the mapper; everything else (known unmapped + unknown)
# is surfaced in the confirm page's collapsed "未导入的旧站字段" section.
MAPPED_KEYS = {
    'sku_name',
    'sku_code',
    'size',
    'sku_original_color',
    'c_id',
    'p_id',
    'original_price',
    'sku_sale_price',
    'sku_discount',
    'sku_introduction',
    'sku_desc',
    'nosepad_type',
    'sku_status',
    'cur_stock_num',
    'gender',
    'bridge',
    'lens_width',
    'frame_width',
    'temple_length',
    'lens_height',
    'frame_weight',
    'pd_range',
    'featrue',
    'matche_standard',
    'matched_max',
    'matched_min',
    'rim',
    'material[]',
    'material',
    'shape[]',
    'shape',
    'color_id',
    'try_img',
    'carousel_img',
}

# Explicit unmapped labels for nicer admin display (unknown keys also included).
UNMAPPED_KEY_LABELS = {
    'b_id': '旧站品牌 b_id',
    'title': 'SEO Title',
    'keywords': 'SEO Keywords',
    'description': 'SEO Description',
    'groom_type': '推荐状态 groom_type',
    'premium': '高级镜架 premium',
    'default_sku': '默认主色 default_sku',
    'sku_sort_score': '排序分 sku_sort_score',
    'sku_sort': '排序 sku_sort',
    'hight_ctr': 'hight_ctr',
    'batch_number': '批次号 batch_number',
    'sku_ext': '备注信息 sku_ext',
    'stock_warn_num': '库存报警 stock_warn_num',
    'degree_limit': '球镜度数限制 degree_limit',
    'degree_cyl_limit': '柱镜度数限制 degree_cyl_limit',
    'max_diameter': '最大直径 max_diameter',
    'special_img': '场景图 special_img',
    'sku_opt': '修改操作标记 sku_opt',
    '$sync_cn': '$sync_cn',
    'conditions[]': '使用场景 conditions[]',
    'style': '风格 style',
    'sun_status': '可加工太阳镜 sun_status',
    'sku_list_img': '列表图 sku_list_img（不导入，前台用轮播首图）',
    'id': '旧站商品 id',
    'main_site_id': '旧站主站 main_site_id',
    'sku_status': '旧站上架状态 sku_status（新导入一律下架）',
}

_COLOR_KEYWORD_SUGGESTIONS = [
    ('tortoise', 'yellow'),
    ('black', 'black'),
    ('gray', 'gray'),
    ('grey', 'gray'),
    ('blue', 'blue'),
    ('navy', 'navy'),
    ('green', 'green'),
    ('olive', 'olive'),
    ('red', 'red'),
    ('maroon', 'maroon'),
    ('brown', 'maroon'),
    ('purple', 'purple'),
    ('orange', 'orange'),
    ('yellow', 'yellow'),
    ('white', 'white'),
    ('silver', 'silver'),
    ('teal', 'teal'),
    ('aqua', 'aqua'),
    ('lime', 'lime'),
    ('fuchsia', 'fuchsia'),
    ('pink', 'fuchsia'),
]


class LegacyImportError(Exception):
    """Raised when input parsing or apply validation fails."""
    def __init__(self, errors: List[str], preview: Optional[dict] = None):
        super().__init__('；'.join(errors))
        self.errors = errors
        self.preview = preview


def _norm_key(text: str) -> str:
    return re.sub(r'[\s\-_]+', '', str(text or '').lower().replace('&', 'and'))


def _scalar(params: Dict[str, List[str]], key: str) -> str:
    vals = params.get(key)
    if not vals:
        return ''
    return vals[0].strip()


_MODEL_UPDATE_FIELD_LABELS = {
    'category': '商品分类',
    'supplier_id': '供应商',
    'price': '销售价',
    'rmb_price': '成本价',
    'description': '英文描述',
    'letter_size': '尺码',
    'string_size': '尺寸串',
    'lens_width': '镜片宽',
    'bridge': '鼻梁宽',
    'temple_length': '镜腿长',
    'frame_width': '镜框宽',
    'lens_height': '镜片高',
    'frame_weight': '框重',
    'pd_lower_range': '瞳距下限',
    'pd_upper_range': '瞳距上限',
    'upper_wearable_width': '适合脸宽上限',
    'lower_wearable_width': '适合脸宽下限',
    'gender': '性别',
    'nose_pad': '鼻托类型',
    'frame_style': '框型',
    'bifocal': '多焦点/双光',
}


def _parse_int(raw: str) -> Optional[int]:
    s = (raw or '').strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        try:
            d = Decimal(s)
            if d.is_finite() and d.copy_abs() <= Decimal('1000000000') and d == int(d):
                return int(d)
        except (DecimalException, ValueError, OverflowError):
            pass
    return None


def _parse_decimal(raw: str) -> Optional[Decimal]:
    s = (raw or '').strip()
    if not s:
        return None
    try:
        d = Decimal(s)
    except (DecimalException, ValueError, OverflowError):
        return None
    if not d.is_finite():
        return None
    return d


def _parse_bool(raw: str) -> bool:
    return (raw or '').strip().lower() in ('1', 'yes', 'true', 'y')


def clean_model_number(raw_sku_code: str) -> str:
    """Propose a valid <=20 char model_number without spaces.

    For example: "CG3201 Clip-on Set" -> "CG3201", "JQ1015" -> "JQ1015",
    "SPR-S660001" -> "SPR-S660001".
    """
    raw = (raw_sku_code or '').strip()
    if not raw:
        return ''
    if ' ' not in raw and len(raw) <= MODEL_MAX_LEN:
        return raw
    # Take the leading code token if it looks like a model code (alnum/hyphen/underscore)
    first_token = raw.split()[0]
    cleaned = re.sub(r'[^A-Za-z0-9_-]+', '', first_token)
    if not cleaned:
        cleaned = re.sub(r'[^A-Za-z0-9_-]+', '', raw)
    return cleaned[:MODEL_MAX_LEN]


def extract_color_display_name(sku_name: str, sku_code: str) -> str:
    """Prefill colour display name by removing the model code prefix from sku_name."""
    name = (sku_name or '').strip()
    code = (sku_code or '').strip()
    if not name:
        return ''
    rem = name
    if code and name.lower().startswith(code.lower()):
        rem = name[len(code):]
    else:
        cleaned = clean_model_number(code)
        if cleaned and name.lower().startswith(cleaned.lower()):
            rem = name[len(cleaned):]
    rem = rem.lstrip(' -_/:')
    if not rem:
        return name
    # Title-case single lowercase words like "translucent" -> "Translucent"
    if rem.islower():
        return rem.title()
    return rem


def suggest_color_base(color_display_name: str) -> Tuple[str, bool]:
    """Return (color_base_name, is_heuristic_guess).

    Exact keyword match returns (value, False); ambiguous names like
    "Translucent" return ('', False) so the admin must pick explicitly.
    """
    low = (color_display_name or '').lower()
    words = re.findall(r'[a-z]+', low)
    for kw, target in _COLOR_KEYWORD_SUGGESTIONS:
        if kw in words:
            heuristic = kw in ('tortoise', 'brown', 'pink')
            return target, heuristic
    return '', False


def suggest_sku(model_number: str, color_base_name: str, taken_skus: set) -> str:
    """Generate a unique <=20-char SKU suggestion using admin_create._COLOR_CODE_MAP.

    Returns '' when all 001..999 suffixes are exhausted instead of proposing an
    already-taken SKU.
    """
    color_code = _COLOR_CODE_MAP.get(color_base_name, '')
    if not color_code:
        color_code = 'CLR'
    max_model_len = SKU_MAX_LEN - len(f'-{color_code}-001')  # 12
    model_prefix = clean_model_number(model_number)[:max_model_len] or 'SKU'
    prefix = f'{model_prefix}-{color_code}-'
    for seq in range(1, 1000):
        candidate = f'{prefix}{seq:03d}'
        if candidate not in taken_skus:
            taken_skus.add(candidate)
            return candidate
    return ''


def parse_legacy_line(raw_line: str, line_no: int) -> dict:
    """Parse one legacy link line into structured params without fetching any URL.

    Accepts:
      - Full URL with any host (e.g. https://admin.lookgorg.com/sku/add?...)
      - Relative URL (e.g. /sku/add?...)
      - Bare query string (e.g. sku_name=...&sku_code=...)
    """
    text = (raw_line or '').strip()
    if not text:
        raise ValueError(f'第 {line_no} 行为空')

    if '?' in text:
        parsed = urlsplit(text)
        qs = parsed.query
        if not qs:
            # Fallback if '?' appeared in an unusual place
            qs = text.split('?', 1)[1]
    elif '=' in text:
        qs = text.lstrip('?')
    else:
        raise ValueError(f'第 {line_no} 行不是有效的旧站链接或查询参数')

    params = parse_qs(qs, keep_blank_values=True, encoding='utf-8', errors='replace')
    if not params:
        raise ValueError(f'第 {line_no} 行未能解析出任何参数')

    sku_code = _scalar(params, 'sku_code')
    sku_name = _scalar(params, 'sku_name')
    if not sku_code:
        raise ValueError(f'第 {line_no} 行缺少 sku_code（型号）')

    carousel_raw = _scalar(params, 'carousel_img')
    carousel_paths = [p.strip() for p in carousel_raw.split(',') if p.strip()]
    try_path = _scalar(params, 'try_img')

    materials = [v.strip() for v in (params.get('material[]') or params.get('material') or []) if v.strip()]
    shapes = [v.strip() for v in (params.get('shape[]') or params.get('shape') or []) if v.strip()]

    # Collect unmapped known fields + any unknown params so nothing is silently lost.
    unmapped = []
    for k, vals in params.items():
        if k in MAPPED_KEYS and k != 'sku_status':
            continue
        display_val = ', '.join(vals) if len(vals) > 1 else (vals[0] if vals else '')
        unmapped.append({
            'key': k,
            'label': UNMAPPED_KEY_LABELS.get(k, f'未知字段 {k}'),
            'value': display_val,
        })

    return {
        'line_no': line_no,
        'raw_params': params,
        'param_count': len(params),
        'sku_code': sku_code,
        'sku_name': sku_name,
        'sku_original_color': _scalar(params, 'sku_original_color'),
        'legacy_id': _scalar(params, 'id'),
        'main_site_id': _scalar(params, 'main_site_id'),
        'c_id': _scalar(params, 'c_id'),
        'p_id': _scalar(params, 'p_id'),
        'color_id': _scalar(params, 'color_id'),
        'size': _scalar(params, 'size'),
        'original_price': _scalar(params, 'original_price'),
        'sku_sale_price': _scalar(params, 'sku_sale_price'),
        'sku_discount': _scalar(params, 'sku_discount'),
        'sku_desc': (params.get('sku_desc') or [''])[0],
        'sku_introduction': (params.get('sku_introduction') or [''])[0],
        'nosepad_type': _scalar(params, 'nosepad_type'),
        'sku_status': _scalar(params, 'sku_status'),
        'cur_stock_num': _scalar(params, 'cur_stock_num'),
        'gender': _scalar(params, 'gender'),
        'bridge': _scalar(params, 'bridge'),
        'lens_width': _scalar(params, 'lens_width'),
        'frame_width': _scalar(params, 'frame_width'),
        'temple_length': _scalar(params, 'temple_length'),
        'lens_height': _scalar(params, 'lens_height'),
        'frame_weight': _scalar(params, 'frame_weight'),
        'pd_range': _scalar(params, 'pd_range'),
        'featrue': _scalar(params, 'featrue'),
        'matche_standard': _scalar(params, 'matche_standard'),
        'matched_max': _scalar(params, 'matched_max'),
        'matched_min': _scalar(params, 'matched_min'),
        'rim': _scalar(params, 'rim'),
        'materials': materials,
        'shapes': shapes,
        'carousel_paths': carousel_paths,
        'try_path': try_path,
        'unmapped': unmapped,
    }


def parse_legacy_text(raw_text: str) -> Tuple[List[dict], List[str]]:
    """Parse multiline textarea text (max 50 non-empty lines)."""
    non_empty = [
        (idx, line.strip())
        for idx, line in enumerate((raw_text or '').splitlines(), start=1)
        if line.strip()
    ]
    if not non_empty:
        return [], ['请粘贴至少一条旧站商品链接']
    if len(non_empty) > MAX_LINES:
        return [], [f'单次最多导入 {MAX_LINES} 条链接，当前输入了 {len(non_empty)} 条']

    rows, errors = [], []
    for line_no, line in non_empty:
        try:
            rows.append(parse_legacy_line(line, line_no))
        except ValueError as exc:
            errors.append(str(exc))
    return rows, errors


# ------------------------------------------------------------------ Image security & download


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f'禁止跳转（HTTP {code} -> {newurl}）', headers, fp,
        )


def validate_legacy_image_path(raw_path: str) -> str:
    """Validate a relative path under https://cdn.leoptique.com/uploads/."""
    path = (raw_path or '').strip()
    if not path:
        raise ValueError('图片路径为空')
    if '://' in path or path.startswith('/') or '\\' in path:
        raise ValueError(f'非法图片路径（不允许协议、域名或绝对路径）：{path}')
    if '?' in path or '#' in path or '//' in path:
        raise ValueError(f'非法图片路径：{path}')
    parts = path.split('/')
    if any(p in ('', '.', '..') for p in parts):
        raise ValueError(f'非法图片路径（包含路径穿越）：{path}')
    if not _SAFE_REL_PATH_RE.match(path):
        raise ValueError(f'非法图片路径（包含不支持的字符）：{path}')
    return path


def build_legacy_image_url(raw_path: str) -> str:
    return CDN_UPLOADS_PREFIX + validate_legacy_image_path(raw_path)


def _extract_response_socket(resp):
    """Extract the underlying socket from an HTTPResponse or test double if present."""
    deadline_sock = getattr(resp, '_deadline_sock', None)
    if deadline_sock is not None:
        return deadline_sock
    if hasattr(resp, 'settimeout') and callable(resp.settimeout):
        return resp
    fp = getattr(resp, 'fp', None)
    if fp is not None and hasattr(fp, '_fp'):
        fp = fp._fp
    raw = getattr(fp, 'raw', None) if fp is not None else None
    return getattr(raw, '_sock', None) if raw is not None else None


def _set_response_socket_timeout(resp, remaining: float, max_timeout: Optional[float] = None) -> None:
    """Clamp the underlying socket timeout to the remaining total deadline."""
    cap = min(float(remaining), float(max_timeout)) if max_timeout is not None else float(remaining)
    timeout = max(0.01, cap)
    sock = _extract_response_socket(resp)
    if sock is not None and hasattr(sock, 'settimeout'):
        try:
            sock.settimeout(timeout)
        except Exception:  # noqa: BLE001 - best effort for non-socket test doubles
            pass


def _read_response_chunk(resp, size: int = DOWNLOAD_READ_CHUNK_BYTES) -> bytes:
    """Perform a single bounded read so slow trickles return control for deadline checks."""
    read1 = getattr(resp, 'read1', None)
    if callable(read1):
        return read1(size)
    return resp.read(size)


class _DownloadCancelState:
    """Thread-safe wall-clock deadline & socket cancellation tracker for a single download."""

    def __init__(self, deadline: float, max_timeout: float):
        self.deadline = deadline
        self.max_timeout = float(max_timeout)
        self._lock = threading.Lock()
        self._cancelled = False
        self._sockets: list = []
        self._closables: list = []

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def remaining(self) -> float:
        if self.cancelled:
            raise TimeoutError('download deadline exceeded')
        rem = self.deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError('download deadline exceeded')
        return rem

    def next_timeout(self) -> float:
        return max(0.01, min(self.max_timeout, self.remaining()))

    def register_socket(self, sock) -> None:
        if sock is None:
            return
        with self._lock:
            if self._cancelled:
                should_close = True
            else:
                if sock not in self._sockets:
                    self._sockets.append(sock)
                should_close = False
        if should_close:
            self._force_close_socket(sock)
            raise TimeoutError('download deadline exceeded')

    def register_closable(self, obj) -> None:
        if obj is None:
            return
        with self._lock:
            if self._cancelled:
                should_close = True
            else:
                if obj not in self._closables:
                    self._closables.append(obj)
                should_close = False
        if should_close:
            self._safe_close(obj)
            raise TimeoutError('download deadline exceeded')

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            sockets = list(self._sockets)
            closables = list(self._closables)
        for sock in sockets:
            self._force_close_socket(sock)
        for obj in closables:
            self._safe_close(obj)

    @staticmethod
    def _force_close_socket(sock) -> None:
        try:
            shutdown = getattr(sock, 'shutdown', None)
            if callable(shutdown):
                shutdown(socket.SHUT_RDWR)
        except Exception:  # noqa: BLE001
            pass
        try:
            close = getattr(sock, 'close', None)
            if callable(close):
                close()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _safe_close(obj) -> None:
        try:
            close = getattr(obj, 'close', None)
            if callable(close):
                close()
        except Exception:  # noqa: BLE001
            pass


class _DeadlineFileWrapper:
    """Wrap HTTPResponse.fp so status-line, header, and body reads obey the wall-clock deadline."""

    def __init__(self, fp, sock, cancel_state: _DownloadCancelState):
        self._fp = fp
        self._sock = sock
        self._cancel_state = cancel_state

    def _prepare_read(self) -> None:
        timeout = self._cancel_state.next_timeout()
        _set_response_socket_timeout(self._sock, timeout)

    def _check_after_read(self) -> None:
        if self._cancel_state.cancelled or time.monotonic() > self._cancel_state.deadline:
            raise TimeoutError('download deadline exceeded')

    def readline(self, limit: int = -1) -> bytes:
        self._prepare_read()
        data = self._fp.readline(limit)
        self._check_after_read()
        return data

    def read(self, amt: int = -1) -> bytes:
        self._prepare_read()
        data = self._fp.read(amt)
        self._check_after_read()
        return data

    def read1(self, amt: int = -1) -> bytes:
        self._prepare_read()
        read1 = getattr(self._fp, 'read1', None)
        data = read1(amt) if callable(read1) else self._fp.read(amt)
        self._check_after_read()
        return data

    def readinto(self, b) -> int:
        self._prepare_read()
        n = self._fp.readinto(b)
        self._check_after_read()
        return n

    def flush(self) -> None:
        self._fp.flush()

    def close(self) -> None:
        self._fp.close()

    def __getattr__(self, name: str):
        return getattr(self._fp, name)


def _make_deadline_response_class(cancel_state: _DownloadCancelState):
    class _DeadlineHTTPResponse(http.client.HTTPResponse):
        def __init__(self, sock, *args, **kwargs):
            cancel_state.register_socket(sock)
            super().__init__(sock, *args, **kwargs)
            self._deadline_sock = sock
            self.fp = _DeadlineFileWrapper(self.fp, sock, cancel_state)

        def begin(self):
            if self._deadline_sock is not None:
                _set_response_socket_timeout(self._deadline_sock, cancel_state.next_timeout())
            return super().begin()

    return _DeadlineHTTPResponse


class _DeadlineHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, cancel_state: _DownloadCancelState, **kwargs):
        self._cancel_state = cancel_state
        self.response_class = _make_deadline_response_class(cancel_state)
        super().__init__(*args, **kwargs)

    def connect(self):
        self.timeout = self._cancel_state.next_timeout()
        super().connect()
        self._cancel_state.register_socket(self.sock)

    def getresponse(self):
        if self.sock is not None:
            _set_response_socket_timeout(self.sock, self._cancel_state.next_timeout())
        return super().getresponse()


class _DeadlineHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, cancel_state: _DownloadCancelState, **kwargs):
        self._cancel_state = cancel_state
        self.response_class = _make_deadline_response_class(cancel_state)
        super().__init__(*args, **kwargs)

    def connect(self):
        self.timeout = self._cancel_state.next_timeout()
        http.client.HTTPConnection.connect(self)
        raw_sock = self.sock
        self._cancel_state.register_socket(raw_sock)
        try:
            server_hostname = self._tunnel_host if self._tunnel_host else self.host
            _set_response_socket_timeout(raw_sock, self._cancel_state.next_timeout())
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=server_hostname)
            self._cancel_state.register_socket(self.sock)
        except Exception:
            self._cancel_state._force_close_socket(raw_sock)
            self.sock = None
            raise

    def getresponse(self):
        if self.sock is not None:
            _set_response_socket_timeout(self.sock, self._cancel_state.next_timeout())
        return super().getresponse()


class _DeadlineHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, cancel_state: _DownloadCancelState, **kwargs):
        super().__init__(**kwargs)
        self._cancel_state = cancel_state

    def https_open(self, req):
        cancel_state = self._cancel_state

        def _conn_factory(host, **kwargs):
            return _DeadlineHTTPSConnection(host, cancel_state=cancel_state, **kwargs)

        return self.do_open(_conn_factory, req, context=self._context)


def download_legacy_image(
    raw_path: str,
    *,
    timeout: int = DOWNLOAD_TIMEOUT,
    deadline_seconds: float = DOWNLOAD_DEADLINE_SECONDS,
    max_bytes: int = MAX_IMAGE_BYTES,
    opener=None,
) -> bytes:
    """Download an image strictly from https://cdn.leoptique.com/uploads/<path>.

    Enforces a cancellable wall-clock deadline across DNS, TCP connect, TLS
    handshake, HTTP response headers, and body reads (running the fetch in a
    worker thread and forcibly closing tracked sockets on expiry, plus per-phase
    socket timeout clamping and bounded read1() operations). Also enforces path
    allowlist, no redirects, and max payload size (10 MB).
    """
    url = build_legacy_image_url(raw_path)
    if not url.startswith(CDN_UPLOADS_PREFIX):
        raise ValueError(f'不允许的图片地址：{url}')

    deadline_limit = float(deadline_seconds)
    if deadline_limit <= 0:
        raise ValueError(f'图片下载总耗时超时（>{deadline_limit:g}s）：{raw_path}')

    req = urllib.request.Request(
        url,
        headers={'User-Agent': 'EyeLoveWear-LegacyImporter/1.0'},
    )
    deadline = time.monotonic() + deadline_limit
    eff_timeout = min(float(timeout), max(0.01, deadline_limit))
    cancel_state = _DownloadCancelState(deadline, float(timeout))
    if opener is None:
        eff_opener = urllib.request.build_opener(
            _NoRedirectHandler,
            _DeadlineHTTPSHandler(cancel_state),
        )
    else:
        eff_opener = opener
        attach = getattr(eff_opener, 'attach_cancel_state', None)
        if callable(attach):
            attach(cancel_state)

    done_event = threading.Event()
    outcome: Dict[str, object] = {}

    def _worker() -> None:
        try:
            with eff_opener.open(req, timeout=eff_timeout) as resp:
                cancel_state.register_closable(resp)
                resp_sock = _extract_response_socket(resp)
                if resp_sock is not None and resp_sock is not resp:
                    cancel_state.register_socket(resp_sock)
                status = getattr(resp, 'status', 200)
                if status >= 300:
                    raise ValueError(f'图片下载被拒绝（HTTP {status}，不允许跳转）')
                final_url = getattr(resp, 'geturl', lambda: url)()
                if final_url and not str(final_url).startswith(CDN_UPLOADS_PREFIX):
                    raise ValueError(f'图片跳转到了非白名单地址：{final_url}')

                chunks = []
                total = 0
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or cancel_state.cancelled:
                        raise ValueError(f'图片下载总耗时超时（>{deadline_limit:g}s）：{raw_path}')
                    _set_response_socket_timeout(resp, remaining, max_timeout=timeout)
                    chunk = _read_response_chunk(resp, DOWNLOAD_READ_CHUNK_BYTES)
                    if time.monotonic() > deadline or cancel_state.cancelled:
                        raise ValueError(f'图片下载总耗时超时（>{deadline_limit:g}s）：{raw_path}')
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f'图片超过大小上限（{max_bytes // (1024 * 1024)} MB）：{raw_path}')
                    chunks.append(chunk)
                outcome['data'] = b''.join(chunks)
        except (TimeoutError, socket.timeout) as exc:
            outcome['error'] = ValueError(f'图片下载总耗时超时（>{deadline_limit:g}s）：{raw_path}')
            outcome['error'].__cause__ = exc
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                err = ValueError(f'图片下载禁止跳转（HTTP {exc.code}）：{raw_path}')
            else:
                err = ValueError(f'图片下载失败（HTTP {exc.code}）：{raw_path}')
            err.__cause__ = exc
            outcome['error'] = err
        except urllib.error.URLError as exc:
            if cancel_state.cancelled or isinstance(exc.reason, (TimeoutError, socket.timeout)):
                err = ValueError(f'图片下载总耗时超时（>{deadline_limit:g}s）：{raw_path}')
            else:
                err = ValueError(f'图片下载失败（网络错误）：{raw_path} ({exc.reason})')
            err.__cause__ = exc
            outcome['error'] = err
        except (http.client.HTTPException, OSError) as exc:
            if cancel_state.cancelled:
                err = ValueError(f'图片下载总耗时超时（>{deadline_limit:g}s）：{raw_path}')
            else:
                err = ValueError(f'图片下载失败（网络错误）：{raw_path} ({exc})')
            err.__cause__ = exc
            outcome['error'] = err
        except BaseException as exc:  # noqa: BLE001
            outcome['error'] = exc
        finally:
            done_event.set()

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()
    finished = done_event.wait(timeout=deadline_limit)
    if not finished:
        cancel_state.cancel()
        close_opener = getattr(eff_opener, 'close', None)
        if callable(close_opener):
            try:
                close_opener()
            except Exception:  # noqa: BLE001
                pass
        worker.join(timeout=0.2)
        raise ValueError(f'图片下载总耗时超时（>{deadline_limit:g}s）：{raw_path}')

    worker.join(timeout=0.2)
    if 'error' in outcome:
        raise outcome['error']
    return outcome['data']


download_legacy_image._accepts_deadline = True


# ------------------------------------------------------------------ Mapping & staging


def _map_tags(values: List[str], category: str, tag_lookup: dict, explicit_map: Optional[dict] = None):
    matched_ids = []
    matched_names = []
    unknown = []
    seen = set()
    for raw in values:
        target_name = explicit_map.get(raw.lower(), raw) if explicit_map else raw
        tag = tag_lookup.get((category, _norm_key(target_name)))
        if tag is None:
            tag = tag_lookup.get((category, _norm_key(raw)))
        if tag is None:
            unknown.append(raw)
        elif tag.pk not in seen:
            seen.add(tag.pk)
            matched_ids.append(tag.pk)
            matched_names.append(tag.name)
    return matched_ids, matched_names, unknown


def _parse_pd_range(raw: str) -> Tuple[Optional[int], Optional[int], bool]:
    m = re.match(r'^\s*(\d+)\s*[-~–]\s*(\d+)\s*$', raw or '')
    if not m:
        return None, None, True
    lo, hi = int(m.group(1)), int(m.group(2))
    if lo > hi:
        lo, hi = hi, lo
    return lo, hi, False


def _save_staged_file(folder: Path, filename: str, data: bytes) -> str:
    safe_name = _safe(filename)
    target = folder / 'files' / safe_name
    target.parent.mkdir(parents=True, exist_ok=True)
    # Deduplicate filename if needed
    stem, ext = os.path.splitext(safe_name)
    idx = 1
    while target.exists():
        safe_name = f'{stem}_{idx}{ext}'
        target = folder / 'files' / safe_name
        idx += 1
    target.write_bytes(data)
    return safe_name


def load_legacy_staging(token: str, user_id: int) -> Optional[Tuple[Path, dict]]:
    """Load staged legacy import metadata, bound to the creating superuser."""
    found = staging.load(token)
    if found is None:
        return None
    folder, meta = found
    if meta.get('kind') != 'legacy_link':
        return None
    if meta.get('user_id') != user_id:
        return None
    return folder, meta


def staged_preview_content_type(meta: dict, filename: str) -> Optional[str]:
    """Return the allowlisted MIME type for a staged preview filename, or None."""
    if not filename or os.path.basename(filename) != filename:
        return None
    ext = os.path.splitext(filename)[1].lower()
    allowed_mime = ALLOWED_EXT_MIME.get(ext)
    if not allowed_mime:
        return None
    for m in meta.get('models', []):
        for r in m.get('rows', []):
            for c_img in r.get('carousel_images', []):
                if c_img.get('staged_file') == filename:
                    return allowed_mime
            t_img = r.get('tryon_image')
            if t_img and t_img.get('staged_file') == filename:
                return allowed_mime
    return None


def _validated_image_ext_and_mime(info: dict) -> Tuple[str, str]:
    fmt = (info.get('format') or '').upper()
    pair = ALLOWED_IMAGE_FORMATS.get(fmt)
    if pair is None:
        raise ValueError(f'不支持的图片格式：{fmt or "未知"}（仅支持 JPEG / PNG / WebP）')
    return pair


def stage_legacy_batch(
    raw_text: str,
    *,
    user_id: int,
    fetcher: Optional[Callable[[str], bytes]] = None,
    max_batch_bytes: int = MAX_BATCH_STAGE_BYTES,
    batch_deadline_seconds: float = BATCH_DOWNLOAD_DEADLINE_SECONDS,
) -> Tuple[Optional[str], dict]:
    """Parse links, inspect DB matches, download/verify images, and stage preview."""
    rows, parse_errors = parse_legacy_text(raw_text)
    if parse_errors:
        raise LegacyImportError(parse_errors)

    fetch_fn = fetcher or download_legacy_image
    batch_deadline = time.monotonic() + float(batch_deadline_seconds)
    total_staged_bytes = 0

    # Tag lookup
    tag_lookup = {}
    for tag in ProductTag.objects.all().order_by('id'):
        tag_lookup.setdefault((tag.category, _norm_key(tag.name)), tag)

    # Staging folder
    staging._cleanup()
    token = secrets.token_hex(16)
    folder = staging.root() / token
    folder.mkdir(parents=True)

    # Detect duplicates inside the batch
    seen_ids = {}
    seen_model_color = {}
    seen_proposed_models = {}
    taken_skus = set(ProductInstance.objects.values_list('sku', flat=True))

    # Group rows by raw sku_code preserving appearance order
    groups_order: List[str] = []
    groups_rows: Dict[str, List[dict]] = {}
    for row in rows:
        code = row['sku_code']
        if code not in groups_rows:
            groups_order.append(code)
            groups_rows[code] = []
        groups_rows[code].append(row)

    model_groups = []
    all_warnings = []

    try:
        for m_idx, raw_code in enumerate(groups_order):
            group_rows = groups_rows[raw_code]
            lead = group_rows[0]
            proposed_mn = clean_model_number(raw_code)

            # Match existing ProductInfo by raw_code first, then cleaned model_number
            existing_product = ProductInfo.objects.current(raw_code)
            if existing_product is None and proposed_mn and proposed_mn != raw_code:
                existing_product = ProductInfo.objects.current(proposed_mn)

            model_warnings = []
            model_errors = []

            if proposed_mn != raw_code:
                model_warnings.append(
                    f'旧型号 "{raw_code}" 含空格或超长，建议新型号编号为 "{proposed_mn}"（可修改），保留原名作英文款名'
                )
            final_preview_mn = (existing_product.model_number if existing_product else proposed_mn).lower()
            if final_preview_mn:
                if final_preview_mn in seen_proposed_models:
                    model_warnings.append(
                        f'清理后的型号编号 "{existing_product.model_number if existing_product else proposed_mn}" '
                        f'与同批次型号 "{seen_proposed_models[final_preview_mn]}" 重复，请修改后再导入'
                    )
                else:
                    seen_proposed_models[final_preview_mn] = raw_code

            # Category mapping (Update 2: all 3 categories imported!)
            mapped_cat = LEGACY_CATEGORY_MAP.get(lead['c_id'], '')
            if not mapped_cat:
                model_warnings.append(
                    f'旧站分类 c_id="{lead["c_id"]}" 未知，请手动选择分类'
                )

            # Gender
            mapped_gender = LEGACY_GENDER_MAP.get(lead['gender'], '')
            if lead['gender'] == '4':
                model_warnings.append('旧站性别为 Kids (4)，新站无儿童选项，请手动选择性别')
            elif not mapped_gender:
                model_warnings.append(f'旧站性别 gender="{lead["gender"]}" 未匹配，请手动选择')

            # Nose pad (pre-select ONLY 1->Standard, 4->Adjustable)
            mapped_nosepad = LEGACY_NOSEPAD_PREFILL.get(lead['nosepad_type'], '')
            if not mapped_nosepad:
                np_label = LEGACY_NOSEPAD_LABELS.get(lead['nosepad_type'], lead['nosepad_type'] or '空')
                model_warnings.append(f'旧站鼻托 {np_label} 未自动匹配，请手动选择')

            # Rim -> frame_style
            mapped_rim = LEGACY_RIM_MAP.get(lead['rim'].lower(), '')
            if not mapped_rim:
                model_warnings.append(f'旧站框型 rim="{lead["rim"]}" 未匹配，请手动选择')

            # Size
            mapped_size = lead['size'].upper() if lead['size'].upper() in VALID_LETTER_SIZES else ''
            if not mapped_size:
                model_warnings.append(f'旧站尺码 size="{lead["size"]}" 未匹配，请手动选择')

            # Measurements
            lens_width = _parse_int(lead['lens_width'])
            bridge = _parse_int(lead['bridge'])
            temple_length = _parse_int(lead['temple_length'])
            frame_width = _parse_int(lead['frame_width'])
            lens_height = _parse_int(lead['lens_height'])
            frame_weight = _parse_int(lead['frame_weight'])
            for label, val in (
                ('镜片宽 lens_width', lens_width),
                ('鼻梁 bridge', bridge),
                ('镜腿 temple_length', temple_length),
                ('镜框宽 frame_width', frame_width),
                ('镜片高 lens_height', lens_height),
                ('框重 frame_weight', frame_weight),
            ):
                if val is None or val <= 0:
                    model_warnings.append(f'{label} 为空或 0，请确认')

            string_size = (
                f'{lens_width}-{bridge}-{temple_length}'
                if all(v is not None and v > 0 for v in (lens_width, bridge, temple_length))
                else ''
            )

            pd_lower, pd_upper, pd_warn = _parse_pd_range(lead['pd_range'])
            if pd_warn:
                model_warnings.append(f'瞳距范围 pd_range="{lead["pd_range"]}" 无法解析，请确认')

            # Wearable widths
            m_std = _parse_int(lead['matche_standard']) or 0
            m_max = _parse_int(lead['matched_max']) or 0
            m_min = _parse_int(lead['matched_min']) or 0
            upper_w = m_max
            if m_min > 0:
                lower_w = m_min
            elif m_std > 4:
                lower_w = m_std - 4
                model_warnings.append(
                    f'matched_min=0，适合脸宽下限按 matche_standard({m_std})-4 = {lower_w} 推算，请确认'
                )
            else:
                lower_w = 0
                model_warnings.append('适合脸宽下限为 0（matched_min=0 且 matche_standard=0），请确认')
            if upper_w <= 0:
                model_warnings.append('适合脸宽上限 matched_max 为 0，请确认')

            # Prices & description
            sale_price = _parse_decimal(lead['sku_sale_price'])
            cost_price = _parse_decimal(lead['original_price'])
            description = (lead['sku_desc'] or '').strip() or (lead['sku_introduction'] or '').strip()
            bifocal = _parse_bool(lead['featrue'])

            # Tags (union across rows in the model group)
            raw_materials = []
            raw_shapes = []
            for r in group_rows:
                for v in r['materials']:
                    if v not in raw_materials:
                        raw_materials.append(v)
                for v in r['shapes']:
                    if v not in raw_shapes:
                        raw_shapes.append(v)

            mat_ids, mat_names, mat_unknown = _map_tags(
                raw_materials, 'Material', tag_lookup, LEGACY_MATERIAL_MAP,
            )
            shape_ids, shape_names, shape_unknown = _map_tags(
                raw_shapes, 'Shape', tag_lookup, None,
            )
            if mat_unknown:
                model_warnings.append(
                    f'材质标签未在新站找到（不会自动新建）：{"、".join(mat_unknown)}'
                )
            if shape_unknown:
                model_warnings.append(
                    f'形状标签未在新站找到（不会自动新建）：{"、".join(shape_unknown)}'
                )

            # Supplier: never guess by old p_id; only prefill from existing model if present
            supplier_id = existing_product.supplier_id if existing_product and existing_product.supplier_id else ''
            if not supplier_id:
                model_warnings.append(f'旧站供应商 p_id={lead["p_id"] or "空"} 需重新选择新站供应商')

            # Model name: existing model keeps its name; new model keeps original name (sku_code / sku_name)
            if existing_product:
                model_name = existing_product.name
            else:
                model_name = raw_code if raw_code else lead['sku_name']

            existing_skus = (
                list(existing_product.productInstance.all().order_by('id'))
                if existing_product
                else []
            )

            sku_entries = []
            for r_idx, row in enumerate(group_rows):
                row_key = f'{m_idx}_{r_idx}'
                row_warnings = []
                row_errors = []

                color_display = extract_color_display_name(row['sku_name'], raw_code)
                if len(color_display) > COLOR_DISPLAY_MAX_LEN:
                    row_warnings.append(
                        f'颜色英文名超过 {COLOR_DISPLAY_MAX_LEN} 字符（当前 {len(color_display)} 字符），导入前请缩短'
                    )
                norm_cd = _norm_key(color_display)

                # In-batch duplicate detection
                dup_reason = None
                if row['legacy_id'] and row['legacy_id'] in seen_ids:
                    dup_reason = f'批次内重复链接（与第 {seen_ids[row["legacy_id"]]} 行相同 id={row["legacy_id"]}）'
                elif (raw_code.lower(), norm_cd) in seen_model_color:
                    dup_reason = f'批次内重复颜色（与第 {seen_model_color[(raw_code.lower(), norm_cd)]} 行相同型号+颜色）'
                if row['legacy_id']:
                    seen_ids.setdefault(row['legacy_id'], row['line_no'])
                seen_model_color.setdefault((raw_code.lower(), norm_cd), row['line_no'])

                # Match existing colour under existing_product
                matched_inst = None
                ambiguous_match = False
                if existing_skus:
                    exact = [
                        inst for inst in existing_skus
                        if _norm_key(inst.color_display_name) == norm_cd
                    ]
                    if len(exact) == 1:
                        matched_inst = exact[0]
                    elif len(exact) > 1:
                        ambiguous_match = True
                        row_warnings.append(
                            f'颜色 "{color_display}" 匹配到多个已有 SKU（{", ".join(i.sku for i in exact)}），已默认跳过，请手动选择目标 SKU 和操作'
                        )

                # Determine default action (ambiguous matches always default to skip)
                if dup_reason:
                    default_action = 'skip'
                    row_warnings.append(dup_reason)
                elif matched_inst is not None or ambiguous_match:
                    default_action = 'skip'
                elif existing_product is not None:
                    default_action = 'add_color'
                else:
                    default_action = 'create'

                # Color base & swatch
                if matched_inst is not None:
                    color_base = matched_inst.color_base_name
                    color_img_id = matched_inst.color_img_id or ''
                    suggested_sku = matched_inst.sku
                else:
                    color_base, is_guess = suggest_color_base(color_display)
                    if is_guess:
                        row_warnings.append(f'基础色根据 "{color_display}" 推测为 {color_base}，请确认')
                    elif not color_base:
                        row_warnings.append(f'颜色 "{color_display}" 未自动匹配基础色，请手动选择')
                    color_img_id = ''
                    suggested_sku = suggest_sku(proposed_mn, color_base, taken_skus)
                    if not suggested_sku:
                        row_warnings.append('该型号+颜色的 SKU 序号（001~999）已用尽，请手动填写唯一 SKU')

                # Stock (clamp 0..100 and flag)
                raw_stock = _parse_int(row['cur_stock_num'])
                if raw_stock is None:
                    stock = 0
                    row_warnings.append('旧站库存为空，默认设为 0，请确认')
                elif raw_stock < 0 or raw_stock > 100:
                    stock = max(0, min(100, raw_stock))
                    row_warnings.append(
                        f'旧站库存 {raw_stock} 超出 0~100 范围，已调整为 {stock}，请确认'
                    )
                else:
                    stock = raw_stock

                # Sale price & discount (Edward 2026-12-16 22:57: sunglasses ignore
                # sku_discount and import at sku_sale_price as-is with reduced_price=0)
                effective_category = existing_product.category if existing_product else mapped_cat
                row_sale_price = _parse_decimal(row['sku_sale_price'])
                if row_sale_price is None:
                    row_sale_price = sale_price or Decimal('0')
                raw_discount = _parse_decimal(row['sku_discount']) or Decimal('0')
                discount_suggestion = None
                sunglasses_discount_notice = ''
                if row_sale_price < Decimal('0') or row_sale_price > MAX_LEGACY_PRICE:
                    row_warnings.append(
                        f'旧站售价 sku_sale_price={row["sku_sale_price"]} 超出合理范围（0~{MAX_LEGACY_PRICE}），请确认修改'
                    )
                elif raw_discount > 0:
                    if raw_discount > MAX_LEGACY_PRICE:
                        row_warnings.append(
                            f'旧站减价 sku_discount={row["sku_discount"]} 超出合理范围（未导入，请确认）'
                        )
                    elif effective_category == ProductInfo.CATEGORY_SUNGLASSES:
                        try:
                            sale_fmt = str(row_sale_price.quantize(Decimal('0.01')))
                            disc_fmt = str(raw_discount.quantize(Decimal('0.01')))
                        except (DecimalException, ValueError, OverflowError):
                            sale_fmt = str(row_sale_price)
                            disc_fmt = str(raw_discount)
                        sunglasses_discount_notice = (
                            f'太阳镜按旧站原价 {sale_fmt} 导入，忽略减价 {disc_fmt}'
                        )
                        row_warnings.append(sunglasses_discount_notice)
                    elif row_sale_price > raw_discount:
                        try:
                            discount_suggestion = str((row_sale_price - raw_discount).quantize(Decimal('0.01')))
                        except (DecimalException, ValueError, OverflowError):
                            row_warnings.append(
                                f'旧站减价 sku_discount={row["sku_discount"]} 无法计算参考折后价（未导入，请确认）'
                            )
                        else:
                            row_warnings.append(
                                f'旧站减价 sku_discount={raw_discount}（参考折后价 {row_sale_price} - {raw_discount} = {discount_suggestion}），默认未导入，请确认'
                            )
                    else:
                        row_warnings.append(
                            f'旧站减价 sku_discount={raw_discount}（未导入，请确认含义）'
                        )

                # Download & inspect carousel images (in order) + try_img
                staged_carousel = []
                carousel_paths = row['carousel_paths']
                if len(carousel_paths) > MAX_IMAGES_PER_ROW:
                    row_errors.append(
                        f'轮播图数量（{len(carousel_paths)}）超过单行上限 {MAX_IMAGES_PER_ROW} 张，已拒绝下载'
                    )
                    carousel_paths = []

                for c_idx, rel_path in enumerate(carousel_paths):
                    remaining_batch = batch_deadline - time.monotonic()
                    if remaining_batch <= 0:
                        raise LegacyImportError([f'本次批量下载图片总耗时超过上限（{batch_deadline_seconds:g}s），请分批导入'])
                    try:
                        if getattr(fetch_fn, '_accepts_deadline', False) is True:
                            img_bytes = fetch_fn(
                                rel_path,
                                deadline_seconds=min(DOWNLOAD_DEADLINE_SECONDS, remaining_batch),
                            )
                        else:
                            img_bytes = fetch_fn(rel_path)
                        if time.monotonic() >= batch_deadline:
                            raise LegacyImportError([f'本次批量下载图片总耗时超过上限（{batch_deadline_seconds:g}s），请分批导入'])
                        if len(img_bytes) > MAX_IMAGE_BYTES:
                            raise ValueError(f'图片超过单张上限（{MAX_IMAGE_BYTES // (1024 * 1024)} MB）')
                        if total_staged_bytes + len(img_bytes) > max_batch_bytes:
                            raise LegacyImportError([
                                f'本次导入图片总大小超过上限（{max_batch_bytes // (1024 * 1024)} MB），请分批导入'
                            ])
                        info, err = img_checks.inspect(img_bytes)
                        if err or info is None:
                            raise ValueError(err or '图片无法解析')
                        ext, mime_type = _validated_image_ext_and_mime(info)
                        staged_name = _save_staged_file(
                            folder, f'row{row_key}_carousel_{c_idx:02d}{ext}', img_bytes,
                        )
                        total_staged_bytes += len(img_bytes)
                        staged_carousel.append({
                            'rel_path': rel_path,
                            'staged_file': staged_name,
                            'width': info['width'],
                            'height': info['height'],
                            'format': info['format'],
                            'mime_type': mime_type,
                            'white_background': bool(info.get('white_background', False)),
                            'sort_order': c_idx,
                        })
                    except LegacyImportError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        if time.monotonic() >= batch_deadline:
                            raise LegacyImportError([f'本次批量下载图片总耗时超过上限（{batch_deadline_seconds:g}s），请分批导入']) from exc
                        row_errors.append(f'轮播图 #{c_idx + 1}（{rel_path}）下载/校验失败：{exc}')

                staged_tryon = None
                if row['try_path']:
                    remaining_batch = batch_deadline - time.monotonic()
                    if remaining_batch <= 0:
                        raise LegacyImportError([f'本次批量下载图片总耗时超过上限（{batch_deadline_seconds:g}s），请分批导入'])
                    try:
                        if getattr(fetch_fn, '_accepts_deadline', False) is True:
                            t_bytes = fetch_fn(
                                row['try_path'],
                                deadline_seconds=min(DOWNLOAD_DEADLINE_SECONDS, remaining_batch),
                            )
                        else:
                            t_bytes = fetch_fn(row['try_path'])
                        if time.monotonic() >= batch_deadline:
                            raise LegacyImportError([f'本次批量下载图片总耗时超过上限（{batch_deadline_seconds:g}s），请分批导入'])
                        if len(t_bytes) > MAX_IMAGE_BYTES:
                            raise ValueError(f'试戴图超过单张上限（{MAX_IMAGE_BYTES // (1024 * 1024)} MB）')
                        if total_staged_bytes + len(t_bytes) > max_batch_bytes:
                            raise LegacyImportError([
                                f'本次导入图片总大小超过上限（{max_batch_bytes // (1024 * 1024)} MB），请分批导入'
                            ])
                        info, err = img_checks.inspect(t_bytes)
                        if err or info is None:
                            raise ValueError(err or '试戴图无法解析')
                        if not info.get('alpha'):
                            raise ValueError('试戴图没有透明通道（alpha），已拒绝')
                        ext, mime_type = _validated_image_ext_and_mime(info)
                        staged_name = _save_staged_file(
                            folder, f'row{row_key}_tryon{ext}', t_bytes,
                        )
                        total_staged_bytes += len(t_bytes)
                        staged_tryon = {
                            'rel_path': row['try_path'],
                            'staged_file': staged_name,
                            'width': info['width'],
                            'height': info['height'],
                            'format': info['format'],
                            'mime_type': mime_type,
                            'alpha': True,
                        }
                    except LegacyImportError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        if time.monotonic() >= batch_deadline:
                            raise LegacyImportError([f'本次批量下载图片总耗时超过上限（{batch_deadline_seconds:g}s），请分批导入']) from exc
                        row_errors.append(f'试戴图（{row["try_path"]}）下载/校验失败：{exc}')

                # Sunglasses always default reduced_price to 0 (even on matched existing SKUs);
                # other categories preserve existing reduced_price unless explicitly changed.
                if effective_category == ProductInfo.CATEGORY_SUNGLASSES:
                    initial_reduced = '0'
                else:
                    initial_reduced = str(matched_inst.reduced_price) if matched_inst else '0'

                all_warnings.extend(row_warnings)
                sku_entries.append({
                    'row_key': row_key,
                    'line_no': row['line_no'],
                    'param_count': row['param_count'],
                    'sku_name': row['sku_name'],
                    'sku_original_color': row['sku_original_color'],
                    'legacy_id': row['legacy_id'],
                    'main_site_id': row['main_site_id'],
                    'color_id_legacy': row['color_id'],
                    'duplicate_reason': dup_reason or '',
                    'matched_instance_id': matched_inst.pk if matched_inst else None,
                    'initial_matched_instance_id': matched_inst.pk if matched_inst else None,
                    'matched_sku': matched_inst.sku if matched_inst else '',
                    'matched_color_display': matched_inst.color_display_name if matched_inst else '',
                    'matched_online': bool(matched_inst.online) if matched_inst else False,
                    'matched_price': str(matched_inst.price) if matched_inst else '',
                    'matched_reduced_price': str(matched_inst.reduced_price) if matched_inst else '',
                    'matched_stock': matched_inst.stock if matched_inst else None,
                    'action': default_action,
                    'requires_row_fields': default_action in ('create', 'add_color', 'update'),
                    'sku': suggested_sku,
                    'color_display_name': color_display,
                    'color_base_name': color_base,
                    'color_img_id': str(color_img_id) if color_img_id else '',
                    'price': str(row_sale_price),
                    'sku_discount_raw': row['sku_discount'],
                    'discount_suggestion': discount_suggestion or '',
                    'sunglasses_discount_notice': sunglasses_discount_notice,
                    'reduced_price': initial_reduced,
                    'initial_reduced_price': initial_reduced,
                    'reduced_price_edited': False,
                    'stock': stock,
                    'stock_raw': row['cur_stock_num'],
                    'carousel_images': staged_carousel,
                    'tryon_image': staged_tryon,
                    'warnings': row_warnings,
                    'errors': row_errors,
                    'unmapped': row['unmapped'],
                })

            requires_model_fields = any(r['action'] in ('create', 'update') for r in sku_entries)
            active_model_warnings = list(model_warnings) if requires_model_fields else []
            all_warnings.extend(active_model_warnings)
            model_groups.append({
                'model_key': str(m_idx),
                'raw_sku_code': raw_code,
                'model_number': existing_product.model_number if existing_product else proposed_mn,
                'name': model_name,
                'existing_product_id': existing_product.pk if existing_product else None,
                'existing_product_model_number': existing_product.model_number if existing_product else '',
                'existing_product_name': existing_product.name if existing_product else '',
                'existing_skus': [
                    {
                        'id': i.pk,
                        'sku': i.sku,
                        'product_id': i.product_id,
                        'color_display_name': i.color_display_name,
                        'online': bool(i.online),
                        'reduced_price': str(i.reduced_price),
                    }
                    for i in existing_skus
                ],
                'c_id_raw': lead['c_id'],
                'c_id_label': LEGACY_CATEGORY_LABELS.get(lead['c_id'], lead['c_id'] or '空'),
                'category': existing_product.category if existing_product else mapped_cat,
                'p_id_raw': lead['p_id'],
                'supplier_id': str(supplier_id) if supplier_id else '',
                'price': str(sale_price) if sale_price is not None else '',
                'rmb_price': str(cost_price) if cost_price is not None else '0',
                'letter_size': mapped_size,
                'letter_size_raw': lead['size'],
                'lens_width': lens_width if lens_width is not None else 0,
                'bridge': bridge if bridge is not None else 0,
                'temple_length': temple_length if temple_length is not None else 0,
                'string_size': string_size,
                'frame_width': frame_width if frame_width is not None else 0,
                'lens_height': lens_height if lens_height is not None else 0,
                'frame_weight': frame_weight if frame_weight is not None else 0,
                'pd_lower_range': pd_lower if pd_lower is not None else 30,
                'pd_upper_range': pd_upper if pd_upper is not None else 80,
                'pd_range_raw': lead['pd_range'],
                'upper_wearable_width': upper_w,
                'lower_wearable_width': lower_w,
                'wearable_raw': f'std={lead["matche_standard"]}, max={lead["matched_max"]}, min={lead["matched_min"]}',
                'gender': mapped_gender,
                'gender_raw': LEGACY_GENDER_LABELS.get(lead['gender'], lead['gender'] or '空'),
                'nose_pad': mapped_nosepad,
                'nose_pad_raw': LEGACY_NOSEPAD_LABELS.get(lead['nosepad_type'], lead['nosepad_type'] or '空'),
                'frame_style': mapped_rim,
                'frame_style_raw': lead['rim'],
                'bifocal': bifocal,
                'featrue_raw': lead['featrue'],
                'description': description,
                'material_tag_ids': mat_ids,
                'material_raw': raw_materials,
                'material_unknown': mat_unknown,
                'shape_tag_ids': shape_ids,
                'shape_raw': raw_shapes,
                'shape_unknown': shape_unknown,
                'model_field_warnings': model_warnings,
                'warnings': active_model_warnings,
                'errors': model_errors,
                'requires_model_fields': requires_model_fields,
                'rows': sku_entries,
            })

        meta = {
            'kind': 'legacy_link',
            'user_id': user_id,
            'line_count': len(rows),
            'warning_count': len(all_warnings),
            'models': model_groups,
        }
        (folder / 'meta.json').write_text(json.dumps(meta, ensure_ascii=False))
        return token, meta
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise


# ------------------------------------------------------------------ Apply & rollback recording


def _extract_payload_override(post_data, meta: dict) -> Optional[dict]:
    """Parse bounded JSON payload from confirm form when present."""
    raw = post_data.get('payload_json', '') if hasattr(post_data, 'get') else ''
    if not raw or not str(raw).strip():
        return None
    raw_str = str(raw)
    if len(raw_str.encode('utf-8')) > MAX_PAYLOAD_JSON_BYTES:
        raise LegacyImportError(['提交的表单数据过大，请减少条数后重试'], preview=meta)
    try:
        parsed = json.loads(raw_str)
    except (ValueError, TypeError) as exc:
        raise LegacyImportError(['提交的表单数据格式无效，请刷新页面后重试'], preview=meta) from exc
    if not isinstance(parsed, dict):
        raise LegacyImportError(['提交的表单数据格式无效，请刷新页面后重试'], preview=meta)
    return parsed


def _merge_post_overrides(meta: dict, post_data) -> dict:
    """Apply admin edits from POST (either payload_json or flat fields) onto a deep copy of staged meta."""
    merged = json.loads(json.dumps(meta))
    payload = _extract_payload_override(post_data, merged)

    if payload is not None:
        models_map = payload.get('models') if isinstance(payload.get('models'), dict) else {}
        rows_map = payload.get('rows') if isinstance(payload.get('rows'), dict) else {}
        for m in merged['models']:
            mk = str(m['model_key'])
            md = models_map.get(mk)
            if isinstance(md, dict):
                for str_field in (
                    'model_number', 'name', 'category', 'supplier_id', 'price',
                    'rmb_price', 'letter_size', 'gender', 'nose_pad', 'frame_style',
                ):
                    if str_field in md:
                        m[str_field] = str(md.get(str_field, '') or '').strip()
                if 'description' in md:
                    m['description'] = str(md.get('description', '') or '')
                if 'bifocal' in md:
                    val = md.get('bifocal')
                    m['bifocal'] = val is True or str(val).lower() in ('1', 'on', 'true')
                for int_field in (
                    'lens_width', 'bridge', 'temple_length', 'frame_width',
                    'lens_height', 'frame_weight', 'pd_lower_range', 'pd_upper_range',
                    'upper_wearable_width', 'lower_wearable_width',
                ):
                    if int_field in md:
                        m[int_field] = str(md.get(int_field, '') or '').strip()
                if 'material_tags' in md:
                    raw_mat = md.get('material_tags') if isinstance(md.get('material_tags'), list) else [md.get('material_tags')]
                    m['_raw_material_tag_ids'] = [str(x).strip() for x in raw_mat if x is not None and str(x).strip() != '']
                    m['material_tag_ids'] = [int(x) for x in m['_raw_material_tag_ids'] if x.isdigit()]
                if 'shape_tags' in md:
                    raw_shp = md.get('shape_tags') if isinstance(md.get('shape_tags'), list) else [md.get('shape_tags')]
                    m['_raw_shape_tag_ids'] = [str(x).strip() for x in raw_shp if x is not None and str(x).strip() != '']
                    m['shape_tag_ids'] = [int(x) for x in m['_raw_shape_tag_ids'] if x.isdigit()]

            for r in m['rows']:
                rk = str(r['row_key'])
                rd = rows_map.get(rk)
                if not isinstance(rd, dict):
                    continue
                if 'action' in rd:
                    r['action'] = str(rd.get('action', 'skip') or 'skip').strip()
                if 'target_instance_id' in rd:
                    tid = str(rd.get('target_instance_id', '') or '').strip()
                    if not tid:
                        r['matched_instance_id'] = None
                    elif tid.isdigit():
                        r['matched_instance_id'] = int(tid)
                    else:
                        r['matched_instance_id'] = None
                        r['_invalid_target_instance_id'] = tid
                for r_str in ('sku', 'color_display_name', 'color_base_name', 'color_img_id', 'price', 'stock'):
                    if r_str in rd:
                        r[r_str] = str(rd.get(r_str, '') or '').strip()
                if 'reduced_price_edited' in rd:
                    r['reduced_price_edited'] = str(rd.get('reduced_price_edited', '') or '').strip().lower() in ('1', 'true', 'yes', 'on')
                    r['_reduced_price_edited_flag_present'] = True
                if 'reduced_price' in rd:
                    r['reduced_price'] = str(rd.get('reduced_price', '') or '').strip()
                    r['_reduced_price_submitted'] = True
        return merged

    # Flat POST fields fallback (smaller batches & direct POST calls)
    for m in merged['models']:
        mk = m['model_key']
        p = f'm_{mk}_'
        for str_field in (
            'model_number', 'name', 'category', 'supplier_id', 'price',
            'rmb_price', 'letter_size', 'gender', 'nose_pad', 'frame_style',
        ):
            if f'{p}{str_field}' in post_data:
                m[str_field] = post_data.get(f'{p}{str_field}', '').strip()
        if f'{p}description' in post_data:
            m['description'] = post_data.get(f'{p}description', '')
        if f'{p}bifocal_present' in post_data:
            m['bifocal'] = post_data.get(f'{p}bifocal') in ('1', 'on', 'true', 'True')
        for int_field in (
            'lens_width', 'bridge', 'temple_length', 'frame_width',
            'lens_height', 'frame_weight', 'pd_lower_range', 'pd_upper_range',
            'upper_wearable_width', 'lower_wearable_width',
        ):
            if f'{p}{int_field}' in post_data:
                m[int_field] = post_data.get(f'{p}{int_field}', '').strip()
        if f'{p}tags_present' in post_data or f'{p}material_tags' in post_data or f'{p}shape_tags' in post_data:
            getlist = getattr(post_data, 'getlist', None)
            if getlist:
                if f'{p}tags_present' in post_data or f'{p}material_tags' in post_data:
                    raw_mat = [str(x).strip() for x in getlist(f'{p}material_tags') if str(x).strip() != '']
                    m['_raw_material_tag_ids'] = raw_mat
                    m['material_tag_ids'] = [int(x) for x in raw_mat if x.isdigit()]
                if f'{p}tags_present' in post_data or f'{p}shape_tags' in post_data:
                    raw_shp = [str(x).strip() for x in getlist(f'{p}shape_tags') if str(x).strip() != '']
                    m['_raw_shape_tag_ids'] = raw_shp
                    m['shape_tag_ids'] = [int(x) for x in raw_shp if x.isdigit()]

        for r in m['rows']:
            rk = r['row_key']
            rp = f'r_{rk}_'
            if f'{rp}action' in post_data:
                r['action'] = post_data.get(f'{rp}action', 'skip').strip()
            if f'{rp}target_instance_id' in post_data:
                tid = post_data.get(f'{rp}target_instance_id', '').strip()
                if not tid:
                    r['matched_instance_id'] = None
                elif tid.isdigit():
                    r['matched_instance_id'] = int(tid)
                else:
                    r['matched_instance_id'] = None
                    r['_invalid_target_instance_id'] = tid
            for r_str in ('sku', 'color_display_name', 'color_base_name', 'color_img_id', 'price', 'stock'):
                if f'{rp}{r_str}' in post_data:
                    r[r_str] = post_data.get(f'{rp}{r_str}', '').strip()
            if f'{rp}reduced_price_edited' in post_data:
                r['reduced_price_edited'] = str(post_data.get(f'{rp}reduced_price_edited', '') or '').strip().lower() in ('1', 'true', 'yes', 'on')
                r['_reduced_price_edited_flag_present'] = True
            if f'{rp}reduced_price' in post_data:
                r['reduced_price'] = post_data.get(f'{rp}reduced_price', '').strip()
                r['_reduced_price_submitted'] = True
    return merged


def _is_reduced_price_explicitly_edited(r: dict, m: dict, target_inst: ProductInstance) -> bool:
    """Return True only when the admin explicitly edited reduced_price on 更新资料."""
    if r.get('_reduced_price_edited_flag_present'):
        return bool(r.get('reduced_price_edited'))
    if not r.get('_reduced_price_submitted'):
        return False
    submitted_raw = str(r.get('reduced_price', '') or '').strip()
    if submitted_raw == '':
        return False
    submitted_dec = _parse_decimal(submitted_raw)
    if submitted_dec is None:
        return True
    initial_dec = _parse_decimal(str(r.get('initial_reduced_price', '0') or '0'))
    if initial_dec is not None and submitted_dec == initial_dec:
        return False
    if m.get('category') != ProductInfo.CATEGORY_SUNGLASSES:
        for es in m.get('existing_skus', []):
            if es.get('id') == target_inst.pk:
                es_dec = _parse_decimal(str(es.get('reduced_price', '0') or '0'))
                if es_dec is not None and submitted_dec == es_dec:
                    return False
                break
    return True


def _refresh_preview_targets(merged: dict, locked_instances_by_product: Dict[int, Dict[int, ProductInstance]]) -> None:
    """Recompute matched SKU metadata and untouched discounts from selected target on redisplay."""
    for m in merged.get('models', []):
        pid = m.get('existing_product_id')
        inst_map = locked_instances_by_product.get(pid, {}) if pid else {}
        if pid and inst_map:
            m['existing_skus'] = [
                {
                    'id': inst.pk,
                    'sku': inst.sku,
                    'product_id': inst.product_id,
                    'color_display_name': inst.color_display_name,
                    'online': bool(inst.online),
                    'reduced_price': str(inst.reduced_price),
                }
                for _, inst in sorted(inst_map.items(), key=lambda kv: kv[0])
            ]
        for r in m.get('rows', []):
            r['requires_row_fields'] = r.get('action') in ('create', 'add_color', 'update')
            tid = r.get('matched_instance_id')
            selected = inst_map.get(tid) if tid else None
            if selected is not None:
                r['matched_sku'] = selected.sku
                r['matched_color_display'] = selected.color_display_name
                r['matched_online'] = bool(selected.online)
                r['matched_price'] = str(selected.price)
                r['matched_reduced_price'] = str(selected.reduced_price)
                r['matched_stock'] = selected.stock
                explicit = r.get('_reduced_price_explicit_edit')
                if explicit is None:
                    explicit = _is_reduced_price_explicitly_edited(r, m, selected)
                if explicit:
                    r['reduced_price_edited'] = True
                else:
                    r['reduced_price'] = (
                        '0'
                        if m.get('category') == ProductInfo.CATEGORY_SUNGLASSES
                        else str(selected.reduced_price)
                    )
                    r['reduced_price_edited'] = False
            else:
                r['matched_sku'] = ''
                r['matched_color_display'] = ''
                r['matched_online'] = False
                r['matched_price'] = ''
                r['matched_reduced_price'] = ''
                r['matched_stock'] = None
        req_model = any(
            r.get('action') in ('create', 'update') for r in m.get('rows', [])
        )
        m['requires_model_fields'] = req_model
        all_model_warns = m.get('model_field_warnings')
        if all_model_warns is None:
            all_model_warns = list(m.get('warnings', []))
            m['model_field_warnings'] = all_model_warns
        m['warnings'] = list(all_model_warns) if req_model else []


def _validate_int_field(val, label, errors, *, min_val=0, max_val=999) -> Optional[int]:
    parsed = _parse_int(str(val))
    if parsed is None:
        errors.append(f'{label} 必须是整数')
        return None
    if parsed < min_val or parsed > max_val:
        errors.append(f'{label} 必须在 {min_val}~{max_val} 之间（当前 {parsed}）')
        return None
    return parsed


def _validate_decimal_field(val, label, errors, *, min_val=Decimal('0'), max_val=Decimal('999.99')) -> Optional[Decimal]:
    parsed = _parse_decimal(str(val))
    if parsed is None:
        errors.append(f'{label} 必须是数字')
        return None
    if parsed < min_val or parsed > max_val:
        errors.append(f'{label} 必须在 {min_val}~{max_val} 之间（当前 {parsed}）')
        return None
    try:
        return parsed.quantize(Decimal('0.01'))
    except (DecimalException, ValueError, OverflowError):
        errors.append(f'{label} 数值无效')
        return None


def _validate_tag_ids(raw_ids, expected_category: str, label: str, valid_tags: dict, errors: List[str]) -> List[int]:
    out = []
    seen = set()
    for raw in raw_ids:
        s = str(raw).strip()
        if not s.isdigit():
            errors.append(f'{label}包含无效标签 ID（{raw}）')
            continue
        tid = int(s)
        tag = valid_tags.get(tid)
        if tag is None or tag.category != expected_category:
            errors.append(f'{label}包含不属于 {expected_category} 分类的标签（id={tid}）')
            continue
        if tid not in seen:
            seen.add(tid)
            out.append(tid)
    return out


class _LegacyFileWriter:
    def __init__(self, batch):
        self.batch = batch
        self.written = []

    def save(self, folder, filename, data):
        path = default_storage.save(
            f'{folder}/import-{self.batch.pk}/{_safe(filename)}',
            ContentFile(data),
        )
        self.written.append(path)
        return path

    def cleanup(self):
        for path in self.written:
            try:
                default_storage.delete(path)
            except Exception:  # noqa: BLE001
                pass


def _record_item(batch, kind, obj, action, label='', before=None, file=''):
    Item.objects.create(
        batch=batch,
        kind=kind,
        object_id=obj.pk,
        action=action,
        label=str(label)[:100],
        before=before,
        file=file,
    )


def apply_legacy_batch(token: str, post_data, *, user) -> Tuple[ProductImportBatch, dict]:
    """Validate admin choices and apply legacy import in a single locked atomic transaction."""
    found = load_legacy_staging(token, user.pk)
    if found is None:
        raise LegacyImportError(['暂存数据已过期或不存在，请重新粘贴链接检查'])
    folder, raw_meta = found
    merged = _merge_post_overrides(raw_meta, post_data)

    SupplierInfo = apps.get_model('Supplier', 'SupplierInfo')

    summary = {
        'models_create': 0,
        'models_update': 0,
        'models_unchanged': 0,
        'skus_create': 0,
        'skus_update': 0,
        'skus_replace_images': 0,
        'skus_unchanged': 0,
        'retire_products': 0,
        'retire_skus': 0,
        'images_carousel': 0,
        'images_detail': 0,
        'images_tryon': 0,
        'images_mask': 0,
    }
    result_items = []
    writer = None
    taken_slugs = set()

    try:
        with transaction.atomic():
            acquire_import_lock()

            # Lock affected existing ProductInfo and ProductInstance rows in deterministic PK order
            staged_product_ids = sorted({
                m['existing_product_id'] for m in merged['models']
                if m.get('existing_product_id')
            })
            locked_products = {
                p.pk: p
                for p in ProductInfo.objects.select_for_update()
                .filter(pk__in=staged_product_ids)
                .order_by('pk')
            }
            locked_instances_by_product: Dict[int, Dict[int, ProductInstance]] = {}
            if staged_product_ids:
                for inst in (
                    ProductInstance.objects.select_for_update()
                    .filter(product_id__in=staged_product_ids)
                    .order_by('pk')
                ):
                    locked_instances_by_product.setdefault(inst.product_id, {})[inst.pk] = inst

            valid_suppliers = {str(s.pk): s for s in SupplierInfo.objects.all()}
            valid_swatches = {str(c.pk): c for c in ProductColorImg.objects.all()}
            valid_tags = {t.pk: t for t in ProductTag.objects.all()}

            errors: List[str] = []
            batch_new_skus = set()
            batch_create_models = set()
            batch_mutated_instances = set()
            existing_model_updates: Dict[int, dict] = {}
            prepared_models = []

            for m in merged['models']:
                active_rows = [r for r in m['rows'] if r['action'] != 'skip']
                if not active_rows:
                    continue

                staged_pid = m.get('existing_product_id')
                existing_product = locked_products.get(staged_pid) if staged_pid else None
                if staged_pid and existing_product is None:
                    errors.append(f'型号 {m["model_number"] or m["raw_sku_code"]}：对应的已有型号（#{staged_pid}）已不存在，请重新检查')
                    continue
                staged_model_number = m.get('existing_product_model_number', '')
                if (
                    existing_product is not None
                    and staged_model_number
                    and existing_product.model_number != staged_model_number
                ):
                    errors.append(
                        f'型号 {staged_model_number}：目标型号在解析后已被修改（现为 "{existing_product.model_number}"），请重新解析'
                    )
                    continue

                creating_model = any(r['action'] == 'create' for r in active_rows)
                updating_model = any(r['action'] == 'update' for r in active_rows)
                model_label = f'型号 {m["model_number"] or m["raw_sku_code"]}'

                if existing_product is not None and creating_model:
                    errors.append(f'{model_label}：已匹配已有型号，不能执行新建型号操作')
                    continue
                if existing_product is None and any(r['action'] in ('add_color', 'replace_images', 'update') for r in active_rows):
                    errors.append(f'{model_label}：新型号仅支持新建型号或跳过操作')
                    continue

                m_vals = {}
                mat_tag_ids: List[int] = []
                shape_tag_ids: List[int] = []
                apply_model_update = False

                if creating_model or updating_model:
                    mn = m['model_number']
                    if not mn:
                        errors.append(f'{model_label}：型号编号不能为空')
                    elif len(mn) > MODEL_MAX_LEN:
                        errors.append(f'{model_label}：型号编号 "{mn}" 超过 {MODEL_MAX_LEN} 字符')
                    elif ' ' in mn:
                        errors.append(f'{model_label}：型号编号 "{mn}" 不能包含空格')

                    if creating_model and mn:
                        mn_key = mn.lower()
                        if mn_key in batch_create_models:
                            errors.append(f'{model_label}：型号编号 "{mn}" 与本次导入中的其他型号重复，请修改')
                        elif ProductInfo.objects.filter(model_number__iexact=mn).exists():
                            errors.append(f'{model_label}：型号编号 "{mn}" 已存在，请修改型号编号或重新检查')
                        batch_create_models.add(mn_key)

                    if m['category'] not in VALID_CATEGORIES:
                        errors.append(f'{model_label}：请选择商品分类（光学眼镜 / 太阳镜 / 夹片套镜）')

                    supplier_raw = str(m.get('supplier_id', '') or '').strip()
                    supplier = valid_suppliers.get(supplier_raw) if supplier_raw else None
                    if not supplier_raw:
                        errors.append(f'{model_label}：必须选择新站供应商')
                    elif supplier is None:
                        errors.append(f'{model_label}：所选供应商无效（id={supplier_raw}）')

                    if m['nose_pad'] not in VALID_NOSEPADS:
                        errors.append(f'{model_label}：必须选择鼻托类型')

                    if m['gender'] not in VALID_GENDERS:
                        errors.append(f'{model_label}：必须选择性别')

                    if m['letter_size'] not in VALID_LETTER_SIZES:
                        errors.append(f'{model_label}：必须选择尺码')

                    if m['frame_style'] not in VALID_FRAME_STYLES:
                        errors.append(f'{model_label}：必须选择框型')

                    price = _validate_decimal_field(m['price'], f'{model_label} 销售价', errors, min_val=Decimal('0.01'))
                    rmb_price = _validate_decimal_field(m['rmb_price'] or '0', f'{model_label} 成本价', errors, min_val=Decimal('0'))

                    lens_w = _validate_int_field(m['lens_width'], f'{model_label} 镜片宽', errors, min_val=1)
                    bridge = _validate_int_field(m['bridge'], f'{model_label} 鼻梁宽', errors, min_val=1)
                    temple = _validate_int_field(m['temple_length'], f'{model_label} 镜腿长', errors, min_val=1)
                    frame_w = _validate_int_field(m['frame_width'], f'{model_label} 镜框宽', errors, min_val=1)
                    lens_h = _validate_int_field(m['lens_height'], f'{model_label} 镜片高', errors, min_val=1)
                    weight = _validate_int_field(m['frame_weight'], f'{model_label} 框重', errors, min_val=0)
                    pd_lo = _validate_int_field(m['pd_lower_range'], f'{model_label} 瞳距下限', errors, min_val=0)
                    pd_hi = _validate_int_field(m['pd_upper_range'], f'{model_label} 瞳距上限', errors, min_val=0)
                    upper_w = _validate_int_field(m['upper_wearable_width'], f'{model_label} 适合脸宽上限', errors, min_val=0)
                    lower_w = _validate_int_field(m['lower_wearable_width'], f'{model_label} 适合脸宽下限', errors, min_val=0)

                    string_size = f'{lens_w}-{bridge}-{temple}'[:10] if all(v is not None for v in (lens_w, bridge, temple)) else ''

                    m_vals = {
                        'model_number': mn,
                        'name': (m['name'] or mn)[:100],
                        'category': m['category'],
                        'supplier_id': supplier.pk if supplier else None,
                        'price': price,
                        'rmb_price': rmb_price,
                        'description': m['description'],
                        'letter_size': m['letter_size'],
                        'string_size': string_size,
                        'lens_width': lens_w,
                        'bridge': bridge,
                        'temple_length': temple,
                        'frame_width': frame_w,
                        'lens_height': lens_h,
                        'frame_weight': weight,
                        'pd_lower_range': pd_lo,
                        'pd_upper_range': pd_hi,
                        'upper_wearable_width': upper_w,
                        'lower_wearable_width': lower_w,
                        'gender': m['gender'],
                        'nose_pad': m['nose_pad'],
                        'frame_style': m['frame_style'],
                        'bifocal': bool(m['bifocal']),
                    }
                    raw_mat_ids = m.get('_raw_material_tag_ids', m.get('material_tag_ids', []))
                    raw_shp_ids = m.get('_raw_shape_tag_ids', m.get('shape_tag_ids', []))
                    mat_tag_ids = _validate_tag_ids(raw_mat_ids, 'Material', f'{model_label} 材质标签', valid_tags, errors)
                    shape_tag_ids = _validate_tag_ids(raw_shp_ids, 'Shape', f'{model_label} 形状标签', valid_tags, errors)

                    if updating_model and existing_product is not None:
                        effective_update_vals = {
                            k: v for k, v in m_vals.items() if k not in ('model_number', 'name')
                        }
                        norm_mat_ids = sorted(mat_tag_ids)
                        norm_shp_ids = sorted(shape_tag_ids)
                        prev_upd = existing_model_updates.get(existing_product.pk)
                        if prev_upd is None:
                            existing_model_updates[existing_product.pk] = {
                                'raw_sku_code': m['raw_sku_code'],
                                'update_vals': effective_update_vals,
                                'material_tag_ids': norm_mat_ids,
                                'shape_tag_ids': norm_shp_ids,
                            }
                            apply_model_update = True
                        else:
                            diff_labels = [
                                _MODEL_UPDATE_FIELD_LABELS.get(k, k)
                                for k, v in effective_update_vals.items()
                                if prev_upd['update_vals'].get(k) != v
                            ]
                            if prev_upd['material_tag_ids'] != norm_mat_ids:
                                diff_labels.append('材质标签')
                            if prev_upd['shape_tag_ids'] != norm_shp_ids:
                                diff_labels.append('形状标签')
                            if diff_labels:
                                errors.append(
                                    f'型号 {existing_product.model_number}：多个型号组'
                                    f'（"{prev_upd["raw_sku_code"]}" 与 "{m["raw_sku_code"]}"）'
                                    f'对同一已有型号提交了冲突的模型级修改（{"、".join(diff_labels)}），请统一后再导入'
                                )
                            else:
                                # Identical model-level updates merged into one operation
                                apply_model_update = False

                model_existing_instances = (
                    locked_instances_by_product.get(existing_product.pk, {})
                    if existing_product is not None
                    else {}
                )
                staged_skus_by_id = {
                    es['id']: es for es in m.get('existing_skus', []) if es.get('id') is not None
                }

                prepared_rows = []
                for r in active_rows:
                    r_label = f'第 {r["line_no"]} 行（{r["sku_name"] or r["sku"]}）'
                    act = r['action']
                    if act not in ('create', 'add_color', 'replace_images', 'update'):
                        errors.append(f'{r_label}：不支持的操作 "{act}"')
                        continue

                    if r.get('errors'):
                        errors.append(f'{r_label}：存在图片下载/校验错误，无法导入（{"；".join(r["errors"])}）')
                        continue

                    if act in ('replace_images', 'update'):
                        if r.get('_invalid_target_instance_id'):
                            errors.append(f'{r_label}：目标 SKU ID 无效（{r["_invalid_target_instance_id"]}）')
                            continue
                        tid = r.get('matched_instance_id')
                        if not tid:
                            errors.append(f'{r_label}：未选择目标已有 SKU，不能执行 "{act}"')
                            continue
                        # Strict membership + freshness check against staged parse snapshot
                        staged_target = staged_skus_by_id.get(tid)
                        target_inst = model_existing_instances.get(tid)
                        if staged_target is None and target_inst is None:
                            errors.append(f'{r_label}：目标 SKU（#{tid}）不属于当前型号，已拒绝跨型号修改')
                            continue
                        if target_inst is None:
                            errors.append(
                                f'{r_label}：目标颜色在解析后已被修改，请重新解析'
                                f'（原目标 SKU "{staged_target["sku"]}" 已不存在或归属已变化）'
                            )
                            continue
                        if staged_target is None:
                            errors.append(
                                f'{r_label}：目标颜色在解析后已被修改，请重新解析'
                                f'（目标 SKU "{target_inst.sku}" 未在本次解析快照中）'
                            )
                            continue
                        staged_sku = staged_target.get('sku', '')
                        staged_owner_pid = staged_target.get('product_id')
                        staged_online = staged_target.get('online')
                        if (
                            target_inst.sku != staged_sku
                            or (staged_owner_pid is not None and target_inst.product_id != staged_owner_pid)
                            or (staged_online is not None and bool(target_inst.online) != bool(staged_online))
                        ):
                            errors.append(
                                f'{r_label}：目标颜色在解析后已被修改，请重新解析'
                                f'（原 {staged_sku} / {"在线" if staged_online else "下架"}，'
                                f'现 {target_inst.sku} / {"在线" if target_inst.online else "下架"}）'
                            )
                            continue
                        if target_inst.pk in batch_mutated_instances:
                            errors.append(f'{r_label}：已有 SKU "{target_inst.sku}" 在本次导入中被多行重复修改')
                            continue
                        batch_mutated_instances.add(target_inst.pk)

                        if act == 'replace_images':
                            if not r['carousel_images'] and not r['tryon_image']:
                                errors.append(f'{r_label}：没有可替换的轮播图或试戴图')
                                continue
                            prepared_rows.append({
                                'action': 'replace_images',
                                'row': r,
                                'target_instance': target_inst,
                            })
                        else:
                            stock = _validate_int_field(r['stock'], f'{r_label} 库存', errors, min_val=0, max_val=100)
                            r_price = _validate_decimal_field(r['price'], f'{r_label} 售价', errors, min_val=Decimal('0.01'))

                            # Sunglasses reset reduced_price to 0 unless admin explicitly edited it;
                            # other categories preserve locked DB reduced_price unless explicitly edited.
                            explicit_edit = _is_reduced_price_explicitly_edited(r, m, target_inst)
                            r['_reduced_price_explicit_edit'] = explicit_edit
                            if not explicit_edit:
                                r_red = (
                                    Decimal('0.00')
                                    if m.get('category') == ProductInfo.CATEGORY_SUNGLASSES
                                    else target_inst.reduced_price
                                )
                            else:
                                r_red = _validate_decimal_field(r['reduced_price'], f'{r_label} 折后价', errors, min_val=Decimal('0'))

                            if r_red is not None and r_price is not None and r_red > Decimal('0') and r_red >= r_price:
                                errors.append(f'{r_label}：折后价（{r_red}）必须小于售价（{r_price}），或设为 0 表示不打折')

                            if r['color_base_name'] not in VALID_COLOR_BASES:
                                errors.append(f'{r_label}：必须选择基础色')
                            color_display = (r.get('color_display_name') or '').strip()
                            if not color_display:
                                errors.append(f'{r_label}：颜色英文名不能为空')
                            elif len(color_display) > COLOR_DISPLAY_MAX_LEN:
                                errors.append(
                                    f'{r_label}：颜色英文名长度（{len(color_display)}）超过 {COLOR_DISPLAY_MAX_LEN} 字符，请缩短'
                                )

                            swatch_raw = str(r.get('color_img_id', '') or '').strip()
                            swatch = valid_swatches.get(swatch_raw) if swatch_raw else None
                            if not swatch_raw:
                                errors.append(f'{r_label}：必须选择颜色色块')
                            elif swatch is None:
                                errors.append(f'{r_label}：所选颜色色块无效（id={swatch_raw}）')

                            prepared_rows.append({
                                'action': 'update',
                                'row': r,
                                'target_instance': target_inst,
                                'values': {
                                    'color_display_name': color_display,
                                    'color_base_name': r['color_base_name'],
                                    'color_img_id': swatch.pk if swatch else None,
                                    'price': r_price,
                                    'reduced_price': r_red,
                                    'stock': stock,
                                },
                            })
                    else:
                        # create or add_color
                        if act == 'add_color' and existing_product is None:
                            errors.append(f'{r_label}：找不到对应的已有型号')
                            continue
                        sku = r['sku']
                        if not sku:
                            errors.append(f'{r_label}：SKU 不能为空')
                        elif len(sku) > SKU_MAX_LEN:
                            errors.append(f'{r_label}：SKU "{sku}" 超过 {SKU_MAX_LEN} 字符')
                        elif ' ' in sku:
                            errors.append(f'{r_label}：SKU "{sku}" 不能包含空格')
                        elif sku in batch_new_skus:
                            errors.append(f'{r_label}：SKU "{sku}" 在本次导入中重复')
                        elif ProductInstance.objects.filter(sku=sku).exists():
                            errors.append(f'{r_label}：SKU "{sku}" 已在数据库中存在')
                        batch_new_skus.add(sku)

                        if r['color_base_name'] not in VALID_COLOR_BASES:
                            errors.append(f'{r_label}：必须选择基础色')
                        color_display = (r.get('color_display_name') or '').strip()
                        if not color_display:
                            errors.append(f'{r_label}：颜色英文名不能为空')
                        elif len(color_display) > COLOR_DISPLAY_MAX_LEN:
                            errors.append(
                                f'{r_label}：颜色英文名长度（{len(color_display)}）超过 {COLOR_DISPLAY_MAX_LEN} 字符，请缩短'
                            )

                        stock = _validate_int_field(r['stock'], f'{r_label} 库存', errors, min_val=0, max_val=100)
                        r_price = _validate_decimal_field(r['price'], f'{r_label} 售价', errors, min_val=Decimal('0.01'))
                        r_red = _validate_decimal_field(r['reduced_price'] or '0', f'{r_label} 折后价', errors, min_val=Decimal('0'))
                        if r_red is not None and r_price is not None and r_red > Decimal('0') and r_red >= r_price:
                            errors.append(f'{r_label}：折后价（{r_red}）必须小于售价（{r_price}），或设为 0 表示不打折')

                        swatch_raw = str(r.get('color_img_id', '') or '').strip()
                        swatch = valid_swatches.get(swatch_raw) if swatch_raw else None
                        if not swatch_raw:
                            errors.append(f'{r_label}：必须选择颜色色块')
                        elif swatch is None:
                            errors.append(f'{r_label}：所选颜色色块无效（id={swatch_raw}）')

                        prepared_rows.append({
                            'action': act,
                            'row': r,
                            'values': {
                                'sku': sku,
                                'color_display_name': color_display,
                                'color_base_name': r['color_base_name'],
                                'color_img': swatch,
                                'price': r_price,
                                'reduced_price': r_red,
                                'stock': stock,
                                # Owner rule: ALL newly imported SKUs stay OFFLINE for review.
                                'online': False,
                            },
                        })

                prepared_models.append({
                    'meta': m,
                    'creating_model': creating_model,
                    'updating_model': updating_model,
                    'apply_model_update': apply_model_update,
                    'existing_product': existing_product,
                    'model_values': m_vals,
                    'material_tag_ids': mat_tag_ids,
                    'shape_tag_ids': shape_tag_ids,
                    'rows': prepared_rows,
                })

            # Validate final colour names & uniqueness across existing, updated, and added rows per model
            existing_scope_rows: Dict[int, List[dict]] = {}
            new_scope_rows: Dict[str, List[dict]] = {}
            for pm in prepared_models:
                ex_p = pm['existing_product']
                if ex_p is not None:
                    for pr in pm['rows']:
                        if pr['action'] in ('update', 'add_color'):
                            existing_scope_rows.setdefault(ex_p.pk, []).append(pr)
                elif pm['creating_model']:
                    mn_key = (pm['meta'].get('model_number') or '').lower()
                    if mn_key:
                        for pr in pm['rows']:
                            if pr['action'] == 'create':
                                new_scope_rows.setdefault(mn_key, []).append(pr)

            for pid, mutated_rows in existing_scope_rows.items():
                updated_ids = {
                    pr['target_instance'].pk
                    for pr in mutated_rows
                    if pr['action'] == 'update'
                }
                untouched_color_map: Dict[str, List[ProductInstance]] = {}
                for inst_pk, inst in locked_instances_by_product.get(pid, {}).items():
                    if inst_pk in updated_ids:
                        continue
                    ck = _norm_key(inst.color_display_name)
                    if ck:
                        untouched_color_map.setdefault(ck, []).append(inst)

                seen_mutated_colors: Dict[str, str] = {}
                for pr in mutated_rows:
                    r = pr['row']
                    r_label = f'第 {r["line_no"]} 行（{r["sku_name"] or r["sku"]}）'
                    cname = pr['values']['color_display_name']
                    if not cname:
                        continue
                    ck = _norm_key(cname)
                    if not ck:
                        errors.append(f'{r_label}：颜色英文名 "{cname}" 无效，请填写有效颜色名')
                        continue
                    if ck in untouched_color_map:
                        conflict_skus = ', '.join(i.sku for i in untouched_color_map[ck])
                        errors.append(
                            f'{r_label}：最终颜色名 "{cname}" 与同一型号已有 SKU（{conflict_skus}）的颜色重复'
                        )
                    elif ck in seen_mutated_colors:
                        errors.append(
                            f'{r_label}：最终颜色名 "{cname}" 与同一型号中 {seen_mutated_colors[ck]} 的颜色重复'
                        )
                    else:
                        seen_mutated_colors[ck] = r_label

            for mn_key, created_rows in new_scope_rows.items():
                seen_new_colors: Dict[str, str] = {}
                for pr in created_rows:
                    r = pr['row']
                    r_label = f'第 {r["line_no"]} 行（{r["sku_name"] or r["sku"]}）'
                    cname = pr['values']['color_display_name']
                    if not cname:
                        continue
                    ck = _norm_key(cname)
                    if not ck:
                        errors.append(f'{r_label}：颜色英文名 "{cname}" 无效，请填写有效颜色名')
                        continue
                    if ck in seen_new_colors:
                        errors.append(
                            f'{r_label}：同一型号下颜色 "{cname}" 与 {seen_new_colors[ck]} 重复'
                        )
                    else:
                        seen_new_colors[ck] = r_label

            if not prepared_models and not errors:
                errors.append('所有行均选择了跳过，没有需要执行的操作')

            if errors:
                _refresh_preview_targets(merged, locked_instances_by_product)
                raise LegacyImportError(errors, preview=merged)

            batch = ProductImportBatch.objects.create(
                created_by=user if user and user.is_authenticated else None,
                original_filename=f'legacy-links ({raw_meta.get("line_count", 0)} lines)',
                options={'source': 'legacy_link'},
                summary=summary,
                warning_count=raw_meta.get('warning_count', 0),
            )
            writer = _LegacyFileWriter(batch)

            for pm in prepared_models:
                if pm['creating_model']:
                    product = ProductInfo.objects.create(**pm['model_values'])
                    _record_item(batch, 'productinfo', product, Item.ACTION_CREATE, product.model_number)
                    for tid in pm['material_tag_ids'] + pm['shape_tag_ids']:
                        valid_tags[tid].product.add(product)
                    summary['models_create'] += 1
                else:
                    product = pm['existing_product']
                    if pm['apply_model_update'] and product is not None:
                        # Update model fields (preserve existing model_number and name)
                        update_vals = dict(pm['model_values'])
                        update_vals.pop('model_number', None)
                        update_vals.pop('name', None)
                        before = {}
                        for f, new_v in update_vals.items():
                            old_v = getattr(product, f)
                            if old_v != new_v:
                                before[f] = _json(old_v)
                                setattr(product, f, new_v)

                        # Update Material & Shape tags and snapshot prior memberships for rollback
                        tag_before = {}
                        for cat, wanted_ids in (
                            ('Material', sorted(pm['material_tag_ids'])),
                            ('Shape', sorted(pm['shape_tag_ids'])),
                        ):
                            old_tags = list(product.productTag.filter(category=cat))
                            old_ids = sorted(t.pk for t in old_tags)
                            if old_ids != wanted_ids:
                                tag_before[cat] = old_ids
                                wanted_set = set(wanted_ids)
                                for t in old_tags:
                                    if t.pk not in wanted_set:
                                        t.product.remove(product)
                                for tid in wanted_ids:
                                    valid_tags[tid].product.add(product)

                        if before:
                            product.save()
                        if tag_before:
                            before['_tags'] = tag_before
                        if before:
                            _record_item(
                                batch, 'productinfo', product, Item.ACTION_UPDATE,
                                product.model_number, before,
                            )
                            summary['models_update'] += 1

                for pr in pm['rows']:
                    act = pr['action']
                    r = pr['row']
                    if act in ('create', 'add_color'):
                        vals = dict(pr['values'])
                        sku = vals.pop('sku')
                        slug = generate_unique_slug_batch(sku, taken_slugs)
                        inst = ProductInstance.objects.create(
                            product=product, sku=sku, slug=slug, **vals,
                        )
                        _record_item(batch, 'productinstance', inst, Item.ACTION_CREATE, inst.sku)
                        summary['skus_create'] += 1

                        # Save carousel images + try-on
                        _write_row_images(folder, r, inst, batch, writer, summary)
                        result_items.append({
                            'action': '新建型号+颜色' if act == 'create' else '新增颜色',
                            'product_id': product.pk,
                            'model_number': product.model_number,
                            'product_name': product.name,
                            'category': product.get_category_display(),
                            'instance_id': inst.pk,
                            'sku': inst.sku,
                            'color_display_name': inst.color_display_name,
                            'online': inst.online,
                            'carousel_count': len(r['carousel_images']),
                            'has_tryon': bool(r['tryon_image']),
                        })

                    elif act == 'replace_images':
                        inst = pr['target_instance']
                        # Record old carousel / mask / tryon rows with ACTION_RETIRE (keeping files on disk!)
                        # so rollback_batch() can restore them cleanly with their original PKs.
                        # Replacing the front carousel photo also retires any existing 'mask' image(s)
                        # so the storefront lens-tint overlay won't reuse stale geometry.
                        if r['carousel_images']:
                            for old_img in list(inst.productImage.filter(image_type__in=('carousel', 'mask'))):
                                _record_item(
                                    batch, 'productimage', old_img, Item.ACTION_RETIRE,
                                    f'{inst.sku} {old_img.image_type} {old_img.sort_order}',
                                    before={
                                        'productInstance_id': inst.pk,
                                        'image': old_img.image.name,
                                        'alt': old_img.alt,
                                        'image_type': old_img.image_type,
                                        'sort_order': old_img.sort_order,
                                        'white_background': bool(old_img.white_background),
                                    },
                                )
                                old_img.delete()
                        if r['tryon_image']:
                            for old_img in list(inst.productImage.filter(image_type='tryon')):
                                _record_item(
                                    batch, 'productimage', old_img, Item.ACTION_RETIRE,
                                    f'{inst.sku} tryon {old_img.sort_order}',
                                    before={
                                        'productInstance_id': inst.pk,
                                        'image': old_img.image.name,
                                        'alt': old_img.alt,
                                        'image_type': old_img.image_type,
                                        'sort_order': old_img.sort_order,
                                        'white_background': bool(old_img.white_background),
                                    },
                                )
                                old_img.delete()

                        _write_row_images(folder, r, inst, batch, writer, summary)
                        summary['skus_replace_images'] += 1
                        result_items.append({
                            'action': '只换图片',
                            'product_id': inst.product_id,
                            'model_number': inst.product.model_number if inst.product else '',
                            'product_name': inst.product.name if inst.product else '',
                            'category': inst.product.get_category_display() if inst.product else '',
                            'instance_id': inst.pk,
                            'sku': inst.sku,
                            'color_display_name': inst.color_display_name,
                            'online': inst.online,
                            'carousel_count': len(r['carousel_images']),
                            'has_tryon': bool(r['tryon_image']),
                        })

                    elif act == 'update':
                        # Owner decision: keep inst.online unchanged; snapshot all changed fields
                        # (including reduced_price) for rollback.
                        inst = pr['target_instance']
                        before = {}
                        for f, new_v in pr['values'].items():
                            old_v = getattr(inst, f)
                            if old_v != new_v:
                                before[f] = _json(old_v)
                                setattr(inst, f, new_v)
                        if before:
                            inst.save()
                            _record_item(
                                batch, 'productinstance', inst, Item.ACTION_UPDATE,
                                inst.sku, before,
                            )
                            summary['skus_update'] += 1
                        result_items.append({
                            'action': '更新资料',
                            'product_id': inst.product_id,
                            'model_number': inst.product.model_number if inst.product else '',
                            'product_name': inst.product.name if inst.product else '',
                            'category': inst.product.get_category_display() if inst.product else '',
                            'instance_id': inst.pk,
                            'sku': inst.sku,
                            'color_display_name': inst.color_display_name,
                            'online': inst.online,
                            'carousel_count': 0,
                            'has_tryon': False,
                        })

            ProductImportBatch.objects.filter(pk=batch.pk).update(summary=summary)
    except BaseException:
        if writer is not None:
            writer.cleanup()
        raise

    staging.delete(token)
    batch.refresh_from_db()
    return batch, {'summary': summary, 'items': result_items}


def _write_row_images(folder: Path, row: dict, inst: ProductInstance, batch, writer, summary):
    for c_img in row['carousel_images']:
        staged_path = folder / 'files' / c_img['staged_file']
        data = staged_path.read_bytes()
        ext = os.path.splitext(c_img['staged_file'])[1].lower() or '.jpg'
        filename = f'{inst.sku}-{c_img["sort_order"]:02d}{ext}'
        storage_path = writer.save('product_images', filename, data)
        img = ProductImage(
            productInstance=inst,
            image_type='carousel',
            sort_order=c_img['sort_order'],
            alt=f'{inst.sku}-img'[:100],
            white_background=bool(c_img['white_background']),
        )
        img.image.name = storage_path
        img.save()
        _record_item(
            batch, 'productimage', img, Item.ACTION_CREATE,
            f'{inst.sku} carousel {c_img["sort_order"]}', file=storage_path,
        )
        summary['images_carousel'] += 1

    t_img = row.get('tryon_image')
    if t_img:
        staged_path = folder / 'files' / t_img['staged_file']
        data = staged_path.read_bytes()
        ext = os.path.splitext(t_img['staged_file'])[1].lower() or '.png'
        filename = f'tryon_{inst.sku}{ext}'
        storage_path = writer.save('product_images', filename, data)
        img = ProductImage(
            productInstance=inst,
            image_type='tryon',
            sort_order=0,
            alt=f'{inst.sku} try-on'[:100],
            white_background=False,
        )
        img.image.name = storage_path
        img.save()
        _record_item(
            batch, 'productimage', img, Item.ACTION_CREATE,
            f'{inst.sku} tryon 0', file=storage_path,
        )
        summary['images_tryon'] += 1
