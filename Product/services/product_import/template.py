"""Blank import template: row 1 keys, row 2 Chinese headers, an example row,
and a Lists sheet with the allowed values (dropdowns on choice columns)."""
import io

from django.apps import apps

from Product.models import ProductTag

from .parse import SHEET_NAME
from .schema import CHOICE, COLUMNS


def build_template(with_example=True) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([c.key for c in COLUMNS])
    ws.append([c.zh + ('' if c.required else '（选填）') for c in COLUMNS])
    if with_example:
        ws.append([c.example for c in COLUMNS])
    bold = Font(bold=True)
    grey = PatternFill('solid', fgColor='EEEEEE')
    for i, c in enumerate(COLUMNS, start=1):
        ws.cell(1, i).font = bold
        ws.cell(2, i).fill = grey
        ws.column_dimensions[get_column_letter(i)].width = max(12, min(40, len(c.example) + 4))
        ws.cell(1, i).number_format = '@'
    ws.freeze_panes = 'C3'

    lists = wb.create_sheet('Lists')
    Supplier = apps.get_model('Supplier', 'SupplierInfo')
    columns = {
        'supplier': list(Supplier.objects.order_by('name').values_list('name', flat=True)),
        'shapes': list(ProductTag.objects.filter(category='Shape').order_by('name')
                       .values_list('name', flat=True)),
        'materials': list(ProductTag.objects.filter(category='Material').order_by('name')
                          .values_list('name', flat=True)),
        'other_tags': list(ProductTag.objects.exclude(category__in=['Shape', 'Material'])
                           .order_by('category', 'name').values_list('name', flat=True)),
    }
    for c in COLUMNS:
        if c.kind == CHOICE:
            columns[c.key] = list(c.choices)
    columns['bifocal'] = columns['online'] = ['TRUE', 'FALSE']
    for j, (key, values) in enumerate(columns.items(), start=1):
        lists.cell(1, j, key).font = bold
        for r, v in enumerate(values, start=2):
            lists.cell(r, j, v)
        letter = get_column_letter(j)
        if key in ('shapes', 'materials', 'other_tags') or not values:
            continue
        col_index = [c.key for c in COLUMNS].index(key) + 1
        target = get_column_letter(col_index)
        dv = DataValidation(type='list', formula1=f'=Lists!${letter}$2:${letter}${len(values) + 1}',
                            allow_blank=True)
        ws.add_data_validation(dv)
        dv.add(f'{target}3:{target}2000')

    help_ws = wb.create_sheet('说明')
    for line in [
        '一行 = 一个颜色（SKU）。同一款的型号信息（价格、尺寸、性别、描述、标签）每行都填一样。',
        '第 1 行是程序读的英文列名，不要改；第 2 行中文说明可以保留。',
        '多个标签用英文分号 ; 隔开，例如：Rectangle; Browline。',
        '已有 SKU：空着的格子 = 不改。新 SKU：必填项不能空，上架（online）留空 = 下架。',
        '图片 zip：每个 SKU 一个文件夹（名字 = SKU），01-front.jpg 是正面白底图（镜片染色用），'
        '其余 02-xxx.jpg、03-xxx.jpg 按编号排；tryon.png = 透明背景试戴图（选填）；'
        '色块放在 _swatches/ 文件夹，文件名写进 swatch 列。',
    ]:
        help_ws.append([line])
    help_ws.column_dimensions['A'].width = 120

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
