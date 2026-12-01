"""Product import from the command line (same code as the admin page).

    python manage.py import_products check  FILE.xlsx [--zip IMAGES.zip] [--retire auto|M1,M2]
                                            [--report report.md] [--json report.json]
    python manage.py import_products apply  FILE.xlsx [--zip ...] [--retire ...] --yes
    python manage.py import_products rollback [--batch ID] --yes
    python manage.py import_products history
    python manage.py import_products template OUT.xlsx

`check` never writes to the database. `apply` runs the check again and
imports in one transaction only when it has no errors. `--retire` takes the
existing products that own the sheet's SKUs offline and renames their SKUs
to <sku>-V1 (see Product/services/product_import/plan.py); default off.
"""
import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from Product.models import ProductImportBatch
from Product.services import product_import as pi
from Product.services.product_import import report
from Product.services.product_import.template import build_template


def _options(opts):
    retire = opts.get('retire') or ''
    if retire == 'auto':
        value = 'auto'
    else:
        value = tuple(m.strip() for m in retire.split(',') if m.strip())
    return pi.Options(retire=value, copy_tryon=not opts.get('no_copy_tryon'))


class Command(BaseCommand):
    help = 'Check / apply / roll back a product import (Excel template + images zip).'

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest='action', required=True)
        for name in ('check', 'apply'):
            p = sub.add_parser(name)
            p.add_argument('excel')
            p.add_argument('--zip', dest='zip_path')
            p.add_argument('--retire', default='',
                           help='"auto" or comma-separated model numbers whose existing '
                                'products are taken offline and renamed (<sku>-V1).')
            p.add_argument('--no-copy-tryon', action='store_true',
                           help='Do not copy try-on images from retired colours.')
            p.add_argument('--report', help='Write the report as Markdown to this file.')
            p.add_argument('--json', help='Write the report as JSON to this file.')
            if name == 'apply':
                p.add_argument('--yes', action='store_true', help='Really import.')
        p = sub.add_parser('rollback')
        p.add_argument('--batch', type=int)
        p.add_argument('--yes', action='store_true')
        sub.add_parser('history')
        p = sub.add_parser('template')
        p.add_argument('out')

    def handle(self, *args, **opts):
        action = opts['action']
        if action in ('check', 'apply'):
            return self._check_apply(action, opts)
        if action == 'rollback':
            return self._rollback(opts)
        if action == 'history':
            for b in ProductImportBatch.objects.all()[:20]:
                self.stdout.write(f'#{b.pk} {b.created_at:%Y-%m-%d %H:%M} {b.status:12} '
                                  f'{b.original_filename} {b.summary}')
            return
        if action == 'template':
            Path(opts['out']).write_bytes(build_template())
            self.stdout.write(f'wrote {opts["out"]}')

    def _check_apply(self, action, opts):
        excel = Path(opts['excel'])
        if not excel.is_file():
            raise CommandError(f'No such file: {excel}')
        zip_path = Path(opts['zip_path']) if opts.get('zip_path') else None
        with excel.open('rb') as ef:
            zf = zip_path.open('rb') if zip_path else None
            try:
                result = pi.check(ef, zf, _options(opts), excel_name=excel.name,
                                  zip_name=zip_path.name if zip_path else '')
            finally:
                if zf:
                    zf.close()
        data = report.build(result)
        md = report.to_markdown(data)
        if opts.get('report'):
            Path(opts['report']).write_text(md, encoding='utf-8')
        if opts.get('json'):
            Path(opts['json']).write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str),
                                          encoding='utf-8')
        for label, n in data['summary']:
            self.stdout.write(f'{label}: {n}')
        self.stdout.write(f'errors {len(data["errors"])}, warnings {len(data["warnings"])}')
        for e in data['errors'][:30]:
            self.stderr.write(f'ERROR row {e["row"]} {e["column"]}: {e["value"]} - {e["message"]}')
        if action == 'check':
            return
        if not result.ok:
            raise CommandError('The check has errors; nothing imported.')
        if not opts.get('yes'):
            raise CommandError('Add --yes to import.')
        try:
            batch = pi.apply(result)
        except ValueError as exc:
            raise CommandError(str(exc))
        self.stdout.write(self.style.SUCCESS(f'Imported as batch #{batch.pk}'))

    def _rollback(self, opts):
        batch = (ProductImportBatch.objects.filter(pk=opts['batch']).first() if opts.get('batch')
                 else pi.latest_applied())
        if batch is None:
            raise CommandError('No applied import to roll back.')
        problems = pi.blockers(batch)
        if problems:
            raise CommandError('; '.join(problems))
        if not opts.get('yes'):
            self.stdout.write(f'Would roll back batch #{batch.pk} ({batch.original_filename}) '
                              f'{batch.summary}. Add --yes.')
            return
        pi.rollback_batch(batch)
        self.stdout.write(self.style.SUCCESS(f'Rolled back batch #{batch.pk}'))
