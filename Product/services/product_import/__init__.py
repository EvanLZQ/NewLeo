"""Product import v1: check (no writes) -> apply (one transaction) -> rollback.

    result = check(excel_file, zip_file, Options(retire='auto'))
    result.ok, result.issues, result.plan.summary()
    batch = apply(result, user=request.user)
    rollback_batch(batch)

Template: one sheet "Products", one row per SKU (see schema.py); images in a
zip as <SKU>/01-front.jpg, <SKU>/02-*.jpg ..., <SKU>/tryon.png, <SKU>/mask.png,
_swatches/<file>.
"""
import hashlib
from dataclasses import dataclass
from typing import Optional

from django.db import transaction

from .apply import apply_plan
from .issues import Issues
from .parse import ZipIndex, index_zip, read_sheet
from .plan import Options, Plan, build_plan
from .rollback import RollbackRefused, acquire_import_lock, blockers, latest_applied, rollback_batch
from .validate import Validated, validate

__all__ = ['check', 'apply', 'Options', 'CheckResult', 'rollback_batch', 'RollbackRefused',
           'blockers', 'latest_applied']


@dataclass
class CheckResult:
    issues: Issues
    validated: Optional[Validated]
    zindex: Optional[ZipIndex]
    plan: Optional[Plan]
    excel_name: str
    excel_bytes: bytes
    zip_name: str
    zip_sha256: str

    @property
    def ok(self):
        return self.plan is not None and not self.issues.errors


def _read(f):
    if f is None:
        return b''
    if hasattr(f, 'seek'):
        f.seek(0)
    data = f.read()
    return data


def check(excel_file, zip_file=None, options: Optional[Options] = None,
          excel_name='', zip_name='') -> CheckResult:
    import io

    options = options or Options()
    issues = Issues()
    excel_bytes = _read(excel_file)
    zip_bytes = _read(zip_file) if zip_file is not None else b''
    sheet = read_sheet(io.BytesIO(excel_bytes), issues)
    zindex = index_zip(io.BytesIO(zip_bytes), issues) if zip_bytes else None
    validated = validate(sheet, issues) if sheet.rows else None
    plan = None
    if validated is not None:
        plan = build_plan(validated, zindex if zindex and zindex.zf else None, options, issues)
    return CheckResult(issues, validated, zindex, plan,
                       excel_name or getattr(excel_file, 'name', '') or 'import.xlsx', excel_bytes,
                       zip_name or (getattr(zip_file, 'name', '') if zip_file is not None else ''),
                       hashlib.sha256(zip_bytes).hexdigest() if zip_bytes else '')


def apply(result: CheckResult, user=None):
    """Re-plan inside the transaction (the database may have changed since the
    check) and apply. Raises ValueError when the fresh check has errors."""
    if result.validated is None or result.plan is None:
        raise ValueError('表格没有可导入的数据')
    if result.issues.errors:
        raise ValueError(f'检查有 {len(result.issues.errors)} 个错误，不能导入')
    with transaction.atomic():
        acquire_import_lock()
        issues = Issues()
        zindex = result.zindex if result.zindex and result.zindex.zf else None
        fresh = build_plan(result.validated, zindex, result.plan.options, issues)
        if issues.errors:
            raise ValueError(f'重新检查发现 {len(issues.errors)} 个错误（数据库在检查之后变了），'
                             f'请重新检查：{issues.errors[0].message}')
        return apply_plan(fresh, zindex, user=user, excel_name=result.excel_name,
                          excel_bytes=result.excel_bytes, zip_name=result.zip_name,
                          zip_sha256=result.zip_sha256,
                          warning_count=len(result.issues.warnings))
