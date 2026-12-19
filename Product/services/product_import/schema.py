"""Columns of the product import template (one row per colour / SKU).

Row 1 holds the English keys below (what the importer reads); row 2 the
Chinese headers (skipped when present). Either header row is accepted as
the key row, so a sheet with only Chinese headers still imports.

`level` says where the value lives: 'model' columns describe the frame model
(ProductInfo) and are repeated on every colour row of that model; 'sku'
columns describe one colour (ProductInstance).
"""
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional, Tuple

from Product.models import ProductInfo, ProductInstance

TEXT, INT, DECIMAL, BOOL, CHOICE, TAGS = 'text', 'int', 'decimal', 'bool', 'choice', 'tags'


def _choices(model, name):
    return tuple(value for value, _ in model._meta.get_field(name).choices)


@dataclass(frozen=True)
class Column:
    key: str
    zh: str
    level: str                      # 'model' | 'sku'
    kind: str
    required: bool = True           # required when the row creates a new object
    field: Optional[str] = None     # model field written (None: handled specially)
    max_length: Optional[int] = None
    min_value: Optional[Decimal] = None
    max_value: Optional[Decimal] = None
    choices: Tuple[str, ...] = ()
    example: str = ''
    help: str = ''
    aliases: Tuple[str, ...] = ()


COLUMNS = [
    Column('model_number', '型号', 'model', TEXT, field='model_number', max_length=20,
           example='3206', help='按文本填写'),
    Column('sku', 'SKU', 'sku', TEXT, field='sku', max_length=20, example='3206-BLK-001',
           help='型号-色码-序号，全站唯一'),
    Column('supplier', '供应商', 'model', TEXT, field=None, example='名迪-丹阳',
           help='后台已有供应商名，逐字一致'),
    Column('name', '英文款名', 'model', TEXT, required=False, field='name', max_length=100,
           example='Sterling', help='选填；已有型号留空=不改'),
    Column('category', '商品分类', 'model', CHOICE, required=False, field='category',
           choices=_choices(ProductInfo, 'category'), example='optical',
           help='选填：optical / sunglasses / clipon，留空默认 optical'),
    Column('description', '英文描述', 'model', TEXT, field='description',
           example='The Urban Titan | Oversized Browline Frames ...'),
    Column('price', '售价 USD', 'model', DECIMAL, field='price',
           min_value=Decimal('0.01'), max_value=Decimal('999.99'), example='24.95'),
    Column('rmb_price', '进价 RMB', 'model', DECIMAL, field='rmb_price',
           min_value=Decimal('0'), max_value=Decimal('999.99'), example='26'),
    Column('reduced_price', '折扣价 USD', 'sku', DECIMAL, required=False, field='reduced_price',
           min_value=Decimal('0'), max_value=Decimal('999.99'), example='0', help='0=无折扣'),
    Column('letter_size', '尺码', 'model', CHOICE, field='letter_size',
           choices=_choices(ProductInfo, 'letter_size'), example='M'),
    Column('lens_width', '镜片宽 mm', 'model', INT, field='lens_width',
           min_value=Decimal(1), max_value=Decimal(999), example='54'),
    Column('bridge', '鼻梁 mm', 'model', INT, field='bridge',
           min_value=Decimal(1), max_value=Decimal(999), example='18'),
    Column('temple_length', '镜腿 mm', 'model', INT, field='temple_length',
           min_value=Decimal(1), max_value=Decimal(999), example='150'),
    Column('lens_height', '镜片高 mm', 'model', INT, field='lens_height',
           min_value=Decimal(1), max_value=Decimal(999), example='42'),
    Column('frame_width', '镜框总宽 mm', 'model', INT, field='frame_width',
           min_value=Decimal(1), max_value=Decimal(999), example='148'),
    Column('upper_wearable_width', '适合脸宽上限 mm', 'model', INT, field='upper_wearable_width',
           min_value=Decimal(0), max_value=Decimal(999), example='158'),
    Column('lower_wearable_width', '适合脸宽下限 mm', 'model', INT, field='lower_wearable_width',
           min_value=Decimal(0), max_value=Decimal(999), example='148'),
    Column('frame_weight', '重量 g', 'model', INT, field='frame_weight',
           min_value=Decimal(0), max_value=Decimal(999), example='15'),
    Column('pd_lower_range', '瞳距下限', 'model', INT, field='pd_lower_range',
           min_value=Decimal(0), max_value=Decimal(999), example='60'),
    Column('pd_upper_range', '瞳距上限', 'model', INT, field='pd_upper_range',
           min_value=Decimal(0), max_value=Decimal(999), example='75'),
    Column('gender', '性别', 'model', CHOICE, field='gender',
           choices=_choices(ProductInfo, 'gender'), example='Unisex'),
    Column('nose_pad', '鼻托', 'model', CHOICE, field='nose_pad',
           choices=_choices(ProductInfo, 'nose_pad'), example='Adjustable'),
    Column('frame_style', '框型', 'model', CHOICE, field='frame_style',
           choices=_choices(ProductInfo, 'frame_style'), example='Full-Rim'),
    Column('bifocal', '双光', 'model', BOOL, required=False, field='bifocal', example='FALSE'),
    Column('shapes', '形状标签', 'model', TAGS, field=None, example='Rectangle; Browline',
           help='英文分号分隔'),
    Column('materials', '材质标签', 'model', TAGS, field=None,
           example='TR90(PC,Ultem); Metal(Alloy)', help='英文分号分隔'),
    Column('other_tags', '其他标签', 'model', TAGS, required=False, field=None,
           example='Sunglasses', help='选填，分号分隔（Usage / Collection 等）'),
    Column('color_display_name', '颜色英文名', 'sku', TEXT, field='color_display_name',
           max_length=100, example='Black and Gold'),
    Column('color_base', '基础色', 'sku', CHOICE, field='color_base_name',
           choices=_choices(ProductInstance, 'color_base_name'), example='black',
           help='单选，用于没有色块图时的纯色圆点', aliases=('color_base_name',)),
    Column('swatch', '色块文件名', 'sku', TEXT, required=False, field=None, max_length=100,
           example='black-and-gold.webp', help='zip 内 _swatches/ 下的文件名；留空按颜色名找已有色块'),
    Column('stock', '库存', 'sku', INT, field='stock',
           min_value=Decimal(0), max_value=Decimal(100), example='15'),
    Column('online', '上架', 'sku', BOOL, required=False, field='online', example='FALSE',
           help='新 SKU 留空=下架'),
]

BY_KEY = {c.key: c for c in COLUMNS}
MODEL_COLUMNS = [c for c in COLUMNS if c.level == 'model' and c.key != 'model_number']
SKU_COLUMNS = [c for c in COLUMNS if c.level == 'sku' and c.key != 'sku']

TAG_CATEGORY = {'shapes': 'Shape', 'materials': 'Material'}


def header_lookup():
    """Map every accepted header spelling (lower-cased) to its column key."""
    out = {}
    for c in COLUMNS:
        for name in (c.key, c.zh, *c.aliases):
            out[name.strip().lower()] = c.key
    return out
