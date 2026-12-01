"""One-off: convert the factory's "产品相关数据1226.xlsx" + carousel photos into
the product import v1 template (Products.xlsx + images.zip).

Does not touch the database. Re-runnable; output is overwritten.

    python tools/convert_batch_1226.py \
        --excel "~/Downloads/Eyelovewear/新站点 第一批产品 /产品相关数据1226.xlsx" \
        --carousel ~/Downloads/Eyelovewear/carousel \
        --chunk "~/Downloads/Eyelovewear/新站点 第一批产品 /chunk" \
        --names names.csv --tryon-dir tryon/ --swatch-db swatch_db.json \
        --out batch1226/

Inputs besides the factory files:
  --names      CSV model_number,name,... (names chosen for the batch)
  --tryon-dir  <SKU>.png cut-outs + manifest.csv (status ok/review/reuse_live);
               only status=ok goes into the zip as <SKU>/tryon.png
  --swatch-db  JSON {"by_sku": {sku: color_img path}, "titles": [[title, path], ...]}
               exported from the target database: existing swatches are reused
               by file name instead of uploading duplicates.

Outputs in --out: Products.xlsx, images.zip, conflicts.csv, color_family.csv,
swatch_todo.csv, convert_log.md.

Rules (Edward, EYE-6): stock 15, online FALSE, gender / rmb_price conflicts
are left per row (the importer warns and takes the most common value; the
same choice is written to conflicts.csv here).
"""
import argparse
import csv
import html
import io
import json
import os
import re
import sys
import zipfile
from collections import Counter, OrderedDict
from pathlib import Path

from openpyxl import Workbook, load_workbook
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

COLUMNS = ['model_number', 'sku', 'supplier', 'name', 'description', 'price', 'rmb_price',
           'reduced_price', 'letter_size', 'lens_width', 'bridge', 'temple_length', 'lens_height',
           'frame_width', 'upper_wearable_width', 'lower_wearable_width', 'frame_weight',
           'pd_lower_range', 'pd_upper_range', 'gender', 'nose_pad', 'frame_style', 'bifocal',
           'shapes', 'materials', 'other_tags', 'color_display_name', 'color_base', 'swatch',
           'stock', 'online']
ZH = {'model_number': '型号', 'sku': 'SKU', 'supplier': '供应商', 'name': '英文款名',
      'description': '英文描述', 'price': '售价 USD', 'rmb_price': '进价 RMB',
      'reduced_price': '折扣价 USD', 'letter_size': '尺码', 'lens_width': '镜片宽 mm',
      'bridge': '鼻梁 mm', 'temple_length': '镜腿 mm', 'lens_height': '镜片高 mm',
      'frame_width': '镜框总宽 mm', 'upper_wearable_width': '适合脸宽上限 mm',
      'lower_wearable_width': '适合脸宽下限 mm', 'frame_weight': '重量 g',
      'pd_lower_range': '瞳距下限', 'pd_upper_range': '瞳距上限', 'gender': '性别',
      'nose_pad': '鼻托', 'frame_style': '框型', 'bifocal': '双光', 'shapes': '形状标签',
      'materials': '材质标签', 'other_tags': '其他标签', 'color_display_name': '颜色英文名',
      'color_base': '基础色', 'swatch': '色块文件名', 'stock': '库存', 'online': '上架'}
SHAPES = {'Rectangle', 'Browline', 'Oval', 'Cat-eye', 'Butterfly', 'Round', 'Square',
          'Geometric', 'Aviator', 'Sport', 'Plastic'}
TAG_FIX = {'Titanium (Alloy)': 'Titanium(Alloy)'}
IMAGE_NAMES = {1: '01-front', 2: '02-angle', 3: '03-side', 4: '04-front-open'}
# colour word -> ProductInstance.color_base_name (first word found wins)
BASE_WORDS = [
    ('black', 'black'), ('gray', 'gray'), ('grey', 'gray'), ('silver', 'silver'),
    ('white', 'white'), ('ivory', 'white'), ('beige', 'white'), ('clear', 'white'),
    ('rose gold', 'yellow'), ('gold', 'yellow'), ('champagne', 'yellow'), ('yellow', 'yellow'),
    ('tortoiseshell', 'yellow'), ('tortoise', 'yellow'), ('leopard', 'maroon'), ('brown', 'maroon'),
    ('red', 'red'), ('pink', 'red'), ('purple', 'purple'), ('navy', 'navy'), ('blue', 'blue'),
    ('green', 'green'), ('orange', 'orange'), ('rainbow', 'fuchsia'), ('colorful', 'fuchsia'),
]
CHUNK_SYNONYMS = {'translucent-pink': 'transparent-pink'}
# same colour, different spelling on the site
TITLE_SYNONYMS = {'tortoiseshell': 'tortoise', 'black and white': 'black & white'}


def text(v):
    if v is None:
        return ''
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return html.unescape(str(v)).replace('\r\n', '\n').strip()


def split_tags(s):
    out, depth, buf = [], 0, ''
    for ch in s:
        depth += ch == '('
        depth -= ch == ')'
        if ch == ',' and depth <= 0:
            out.append(buf.strip())
            buf = ''
        else:
            buf += ch
    out.append(buf.strip())
    return [TAG_FIX.get(t, t) for t in out if t]


def color_base(display, existing):
    if display in existing:
        return existing[display]
    low = display.lower()
    hits = [(low.find(word), base) for word, base in BASE_WORDS if word in low]
    if hits:
        return min(hits)[1]
    return 'fuchsia'


def slug(s):
    return re.sub(r'[^a-z0-9]+', '-', s.lower().replace('&', 'and')).strip('-')


def frame_colour(path):
    im = Image.open(path).convert('RGB').resize((300, 150))
    px = list(im.get_flattened_data() if hasattr(im, 'get_flattened_data') else im.getdata())
    bg = sorted(px, key=sum)[-1]
    frame = [p for p in px if sum(bg) - sum(p) > 60]
    if not frame:
        return bg
    frame.sort(key=sum)
    return frame[len(frame) // 2]


def mean_colour(path):
    im = Image.open(path).convert('RGB').resize((8, 8))
    px = list(im.get_flattened_data() if hasattr(im, 'get_flattened_data') else im.getdata())
    return tuple(sum(c[i] for c in px) // len(px) for i in range(3))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--excel', required=True)
    ap.add_argument('--carousel', required=True)
    ap.add_argument('--chunk', required=True)
    ap.add_argument('--names', required=True)
    ap.add_argument('--tryon-dir')
    ap.add_argument('--swatch-db', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--stock', type=int, default=15)
    a = ap.parse_args()
    out = Path(os.path.expanduser(a.out))
    out.mkdir(parents=True, exist_ok=True)
    log = []

    wb = load_workbook(os.path.expanduser(a.excel), data_only=True)
    prod = list(wb['Product'].iter_rows(values_only=True))
    head = prod[0]
    rows = [dict(zip(head, r)) for r in prod[1:] if any(v not in (None, '') for v in r)]
    imgs = {text(r[0]): [text(x) for x in r[1:5]]
            for r in list(wb['ProductImage'].iter_rows(values_only=True))[1:] if r[0]}

    names = {}
    with open(os.path.expanduser(a.names), encoding='utf-8-sig') as fh:
        for r in csv.DictReader(fh):
            names[r['model_number']] = r['name']

    sdb = json.load(open(os.path.expanduser(a.swatch_db)))
    by_sku = {k: os.path.basename(v) for k, v in (sdb.get('by_sku') or {}).items()}
    titles = OrderedDict()
    for title, path in sdb.get('titles') or []:
        titles.setdefault(title.lower(), os.path.basename(path))
        titles.setdefault(title.lower().replace(' & ', ' and '), os.path.basename(path))
    db_files = {os.path.basename(p).lower() for _, p in sdb.get('titles') or []}

    chunk_dir = Path(os.path.expanduser(a.chunk))
    chunk = {p.name: p for p in chunk_dir.iterdir() if p.suffix.lower() == '.webp'}
    chunk_by_stem = {p.stem.lower(): p.name for p in chunk.values()}
    chunk_colours = {n: mean_colour(p) for n, p in chunk.items()}

    carousel = {}
    for d, _, files in os.walk(os.path.expanduser(a.carousel)):
        for f in files:
            carousel.setdefault(f, os.path.join(d, f))

    tryon_ok = set()
    if a.tryon_dir:
        with open(Path(a.tryon_dir) / 'manifest.csv', encoding='utf-8-sig') as fh:
            tryon_ok = {r['sku'] for r in csv.DictReader(fh) if r['status'] == 'ok'}

    existing_base = {}
    # existing display -> base on the site (most common), so names map the same way
    base_hint = sdb.get('base_by_display') or {}
    existing_base.update(base_hint)

    # model-level conflicts (same rule as the importer: most common, tie = first row)
    model_cols = ['supplier', 'description', 'price', 'rmb_price', 'letter_size', 'lens_width',
                  'bridge', 'temple_length', 'lens_height', 'frame_width', 'upper_wearable_width',
                  'lower_wearable_width', 'frame_weight', 'pd_lower_range', 'pd_upper_range',
                  'gender', 'nose_pad', 'frame_style', 'bifocal', 'product_tag']
    groups = OrderedDict()
    for i, r in enumerate(rows, start=2):
        groups.setdefault(text(r['model_number']), []).append((i, r))
    conflicts = []
    for m, lst in groups.items():
        for c in model_cols:
            vals = [(i, text(r[c])) for i, r in lst]
            cnt = Counter(v for _, v in vals)
            if len(cnt) > 1:
                top = max(cnt.values())
                chosen = next(v for _, v in vals if cnt[v] == top)
                conflicts.append([m, c, chosen, '; '.join(f'第{i}行={v}' for i, v in vals),
                                  '; '.join(r['sku'] for i, r in lst if text(r[c]) != chosen)])

    out_wb = Workbook()
    ws = out_wb.active
    ws.title = 'Products'
    ws.append(COLUMNS)
    ws.append([ZH[c] for c in COLUMNS])
    families, todo, swatch_files, swatch_map = [], [], {}, []
    zbuf = io.BytesIO()
    zf = zipfile.ZipFile(zbuf, 'w', zipfile.ZIP_STORED)
    n_img = n_tryon = 0
    for i, r in enumerate(rows, start=2):
        model, sku = text(r['model_number']), text(r['sku'])
        display = text(r['color_display_name'])
        tags = split_tags(text(r['product_tag']))
        shapes = [t for t in tags if t in SHAPES]
        materials = [t for t in tags if t not in SHAPES]
        families.append([sku, display, text(r['color_base_name'])])

        # swatch
        sw, how = '', ''
        if sku in by_sku:
            sw, how = by_sku[sku], '沿用线上老 SKU 的色块'
        elif TITLE_SYNONYMS.get(display.lower(), display.lower()) in titles:
            sw, how = titles[TITLE_SYNONYMS.get(display.lower(), display.lower())], '按颜色名匹配已有色块'
        else:
            stem = CHUNK_SYNONYMS.get(slug(display), slug(display))
            if stem in chunk_by_stem:
                sw, how = chunk_by_stem[stem], 'chunk 文件名与颜色名一致'
        swatch_map.append([sku, display, sw, how])
        if sw and sw.lower() not in db_files and sw in chunk:
            swatch_files[sw] = chunk[sw]
        if not sw:
            fc = frame_colour(carousel[imgs[sku][0]])
            near = sorted(chunk_colours,
                          key=lambda n: sum((x - y) ** 2 for x, y in zip(fc, chunk_colours[n])))[:3]
            todo.append([sku, display, text(r['color_base_name']), '#%02x%02x%02x' % fc,
                         ' / '.join(near)])

        ws.append([model, sku, text(r['supplier']), names.get(model, ''), text(r['description']),
                   text(r['price']), text(r['rmb_price']), text(r['reduced_price']) or '0',
                   text(r['letter_size']), text(r['lens_width']), text(r['bridge']),
                   text(r['temple_length']), text(r['lens_height']), text(r['frame_width']),
                   text(r['upper_wearable_width']), text(r['lower_wearable_width']),
                   text(r['frame_weight']), text(r['pd_lower_range']), text(r['pd_upper_range']),
                   text(r['gender']), text(r['nose_pad']), text(r['frame_style']),
                   'TRUE' if r['bifocal'] in (True, 'TRUE', 'True', 1) else 'FALSE',
                   '; '.join(shapes), '; '.join(materials), '', display,
                   color_base(display, existing_base), sw, str(a.stock), 'FALSE'])

        for k, fname in enumerate(imgs.get(sku, []), start=1):
            if not fname:
                continue
            src = carousel.get(fname)
            if src is None:
                log.append(f'- 缺图：{sku} image{k} {fname}')
                continue
            ext = os.path.splitext(fname)[1].lower()
            zf.write(src, f'{sku}/{IMAGE_NAMES[k]}{ext}')
            n_img += 1
        if sku in tryon_ok:
            zf.write(Path(a.tryon_dir) / f'{sku}.png', f'{sku}/tryon.png')
            n_tryon += 1
    for name, path in swatch_files.items():
        zf.write(path, f'_swatches/{name}')
    zf.close()

    for c in range(1, len(COLUMNS) + 1):
        for rr in range(1, ws.max_row + 1):
            ws.cell(rr, c).number_format = '@'
    out_wb.save(out / 'Products.xlsx')
    (out / 'images.zip').write_bytes(zbuf.getvalue())

    def write_csv(name, header, data):
        with open(out / name, 'w', newline='', encoding='utf-8-sig') as fh:
            w = csv.writer(fh)
            w.writerow(header)
            w.writerows(data)
    write_csv('conflicts.csv', ['model_number', 'column', 'chosen', 'values', 'skus_overridden'],
              conflicts)
    write_csv('color_family.csv', ['sku', 'color_display_name', 'factory_color_base_name'], families)
    write_csv('swatch_map.csv', ['sku', 'color_display_name', 'swatch', 'how'], swatch_map)
    write_csv('swatch_todo.csv', ['sku', 'color_display_name', 'factory_color_base_name',
                                  'frame_colour', 'nearest_chunk_swatches'], todo)
    swatched = len(rows) - len(todo)
    log = ['# convert_batch_1226', '',
           f'- 行 {len(rows)}，型号 {len(groups)}',
           f'- 图片 {n_img} 张，试戴图 {n_tryon} 张（status=ok）',
           f'- 色块：{swatched} 个 SKU 已对上（新上传 {len(swatch_files)} 个 chunk 文件），'
           f'{len(todo)} 个待人工（swatch_todo.csv）',
           f'- 型号级冲突 {len(conflicts)} 处（conflicts.csv）', ''] + log
    (out / 'convert_log.md').write_text('\n'.join(log) + '\n', encoding='utf-8')
    print('\n'.join(log))


if __name__ == '__main__':
    main()
