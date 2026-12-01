"""Check report as plain data (admin template / JSON) and Markdown (command)."""
from .plan import column_label

SUMMARY_LABELS = [
    ('models_create', '新建产品（型号）'), ('models_update', '更新产品'),
    ('models_unchanged', '产品无变化'),
    ('skus_create', '新建 SKU'), ('skus_update', '更新 SKU'), ('skus_unchanged', 'SKU 无变化'),
    ('retire_products', '下架的老产品'), ('retire_skus', '下架并改名的老 SKU'),
    ('images_carousel', '产品图'), ('images_detail', '细节图'), ('images_tryon', '试戴图（zip）'),
    ('tryon_copies', '试戴图（从老 SKU 复制）'), ('images_mask', '遮罩图'),
    ('swatches_new', '新色块'), ('skus_without_swatch', '新 SKU 没有色块'),
]


def _fmt(v):
    if isinstance(v, (list, tuple)):
        return '; '.join(str(x) for x in v)
    if v is None:
        return '（空）'
    s = str(v)
    return s if len(s) <= 60 else s[:57] + '...'


def build(result):
    plan = result.plan
    data = {
        'ok': result.ok,
        'excel': result.excel_name,
        'zip': result.zip_name,
        'errors': [i.as_dict() for i in result.issues.errors],
        'warnings': [i.as_dict() for i in result.issues.warnings],
        'summary': [],
        'retire': [],
        'models': [],
    }
    if plan is None:
        return data
    summary = plan.summary()
    data['summary'] = [(label, summary[key]) for key, label in SUMMARY_LABELS]
    data['options'] = plan.options.as_dict()
    for rp in plan.retire:
        data['retire'].append({
            'product': f'#{rp.product.pk} {rp.product.model_number} {rp.product.name}',
            'renames': [(r.instance.sku, r.new_sku, 'online' if r.instance.online else 'offline')
                        for r in rp.renames]})
    for mp in plan.models:
        entry = {
            'model_number': mp.group.model_number,
            'row': mp.group.first_row,
            'action': mp.action,
            'product': f'#{mp.product.pk}' if mp.product else '',
            'name': mp.values.get('name') or (mp.product.name if mp.product else ''),
            'changes': [(column_label(f), _fmt(o), _fmt(n)) for f, (o, n) in mp.changes.items()],
            'tag_changes': [(c, _fmt(o), _fmt(n)) for c, (o, n) in mp.tag_changes.items()],
            'skus': [],
        }
        for sp in mp.skus:
            entry['skus'].append({
                'sku': sp.row.sku, 'row': sp.row.row, 'action': sp.action,
                'colour': sp.values.get('color_display_name') or (
                    sp.instance.color_display_name if sp.instance else ''),
                'changes': [(f, _fmt(o), _fmt(n)) for f, (o, n) in sp.changes.items()],
                'swatch': (sp.swatch_file or (sp.color_img.title if sp.color_img else '')),
                'images': ', '.join(
                    ('tryon(复制)' if ip.copy_from is not None else
                     f'{ip.image_type}{"" if ip.image_type != "carousel" else f" {ip.sort_order:02d}"}')
                    for ip in sp.images),
            })
        data['models'].append(entry)
    return data


def _issue_lines(items):
    lines = ['| 行 | 列 | 值 | 说明 |', '|---|---|---|---|']
    for i in items:
        msg = i['message'].replace('|', '\\|').replace('\n', ' ')
        val = (i['value'] or '').replace('|', '\\|').replace('\n', ' ')
        lines.append(f"| {i['row'] or ''} | {i['column'] or ''} | {val} | {msg} |")
    return lines


def to_markdown(data, title='产品导入检查报告'):
    out = [f'# {title}', '',
           f"- Excel：`{data['excel']}`" + (f"；zip：`{data['zip']}`" if data['zip'] else '；无 zip'),
           f"- 选项：{data.get('options', {})}",
           f"- 结果：**{'可以导入' if data['ok'] else '有错误，不能导入'}**；"
           f"错误 {len(data['errors'])}，警告 {len(data['warnings'])}", '']
    if data['summary']:
        out += ['## 汇总', '', '| 项 | 数量 |', '|---|---|']
        out += [f'| {k} | {v} |' for k, v in data['summary']]
        out.append('')
    if data['errors']:
        out += ['## 错误（必须修改）', ''] + _issue_lines(data['errors']) + ['']
    if data['retire']:
        out += ['## 将下架并改名的老产品', '']
        for r in data['retire']:
            out.append(f"- {r['product']}：" + '，'.join(f'{a} → {b}（原 {s}）' for a, b, s in r['renames']))
        out.append('')
    if data['warnings']:
        out += ['## 警告', ''] + _issue_lines(data['warnings']) + ['']
    if data['models']:
        out += ['## 逐个型号', '', '| 行 | 型号 | 动作 | 名字 | SKU（动作 / 颜色 / 色块 / 图片） | 变化 |',
                '|---|---|---|---|---|---|']
        for m in data['models']:
            skus = '<br>'.join(f"{s['sku']} {s['action']} / {s['colour']} / {s['swatch'] or '无色块'} / "
                               f"{s['images'] or '无图'}" for s in m['skus'])
            changes = '<br>'.join(f'{f}: {o} → {n}' for f, o, n in m['changes'] + m['tag_changes'])
            for s in m['skus']:
                if s['changes']:
                    changes += '<br>' + s['sku'] + ': ' + ', '.join(f'{f} {o}→{n}' for f, o, n in s['changes'])
            out.append(f"| {m['row']} | {m['model_number']} | {m['action']} {m['product']} | "
                       f"{m['name']} | {skus} | {changes} |")
    return '\n'.join(out) + '\n'
