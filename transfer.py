"""Read and write backups using the reference spreadsheet's layout."""
import csv
import io
from datetime import date, datetime
from decimal import Decimal
from zipfile import BadZipFile, ZipFile
from xml.etree.ElementTree import ParseError

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.utils.exceptions import InvalidFileException

HEADERS = ('Period', 'Accounts', 'Category', 'Subcategory', 'Note', 'EUR',
           'Income/Expense', 'Tag', 'Description', 'Amount', 'Currency', 'Accounts')
ACCOUNTS_IN = {'Card': 'Credit Card', 'Bank Accounts': 'Bank Account', 'Coupons': 'Gift Coupon'}
ACCOUNTS_OUT = {value: key for key, value in ACCOUNTS_IN.items()}


def transaction_key(fields, row):
    item = dict(zip(fields, row))
    item['amount'] = Decimal(str(item['amount']))
    return tuple(item[field] for field in fields)


def export_data(fields, rows, format_name):
    def converted_rows():
        seen = set()
        for row in rows:
            key = transaction_key(fields, row)
            if key in seen:
                continue
            seen.add(key)
            item = dict(zip(fields, row))
            amount = item['amount']
            yield (date.fromisoformat(item['date']).strftime('%d.%m.%Y'),
                   ACCOUNTS_OUT.get(item['account'], item['account']), item['category'], '', item['note'],
                   amount if item['currency'] == 'EUR' else '',
                   'Income' if item['type'] == 'Income' else 'Exp.', '', item['description'],
                   amount, item['currency'], amount)

    if format_name == 'csv':
        output = io.StringIO(newline='')
        writer = csv.writer(output)
        writer.writerow(HEADERS)
        for row in converted_rows():
            if any(str(value).lstrip(' \t\r\n').startswith(('=', '+', '-', '@')) for value in row):
                raise ValueError('CSV contains spreadsheet formulas; export as XLSX instead.')
            writer.writerow(row)
        return output.getvalue().encode('utf-8-sig'), 'text/csv'
    if format_name == 'xlsx':
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'Sheet1'
        sheet.append(HEADERS)
        for row in converted_rows():
            # Excel files can't hold control characters, and a single one fails the whole export.
            sheet.append([float(Decimal(value)) if index in (5, 9, 11) and value != '' else ILLEGAL_CHARACTERS_RE.sub('', value)
                          for index, value in enumerate(row)])
            for cell in sheet[sheet.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = 's'
        output = io.BytesIO()
        workbook.save(output)
        return output.getvalue(), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    raise ValueError('Choose CSV or XLSX format.')


def import_data(upload, fields):
    filename = (upload.filename or '').lower()
    try:
        if filename.endswith('.csv'):
            rows = list(csv.reader(io.StringIO(upload.read().decode('utf-8-sig')), strict=True))
        elif filename.endswith('.xlsx'):
            data = upload.read()
            with ZipFile(io.BytesIO(data)) as archive:
                if sum(item.file_size for item in archive.infolist()) > 50 * 1024 * 1024:
                    raise ValueError('Spreadsheet is too large.')
            workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
            try:
                rows = []
                for row in workbook.active.iter_rows():
                    if any(cell.data_type == 'f' for cell in row):
                        raise ValueError('Formulas are not allowed in imports.')
                    rows.append([cell.value for cell in row])
            finally:
                workbook.close()
        else:
            raise ValueError('Choose a CSV or XLSX file.')
        if not rows:
            raise ValueError('Backup is empty.')
        headers = tuple(rows[0])
        legacy = len(headers) == len(set(headers)) and set(fields).issubset(headers)
        if not legacy and headers != HEADERS:
            raise ValueError('Backup columns do not match the reference spreadsheet.')
        result = []
        for number, row in enumerate(rows[1:], 2):
            if not any(value is not None and value != '' for value in row):
                continue
            if len(row) != len(headers):
                raise ValueError(f'Invalid row {number}.')
            if legacy:
                item = dict(zip(headers, row))
                item = {key: value.isoformat()[:10] if isinstance(value, (date, datetime)) else value if value is not None else '' for key, value in item.items()}
            else:
                period, account, category, subcategory, note, _, kind, tag, description, amount, currency, _ = row
                if subcategory or tag:
                    raise ValueError(f'Row {number}: subcategory and tag are not supported.')
                try:
                    day = period.date() if isinstance(period, datetime) else period if isinstance(period, date) else datetime.strptime(str(period), '%d.%m.%Y').date()
                except ValueError as exc:
                    raise ValueError(f'Row {number}: invalid period.') from exc
                item = {'date': day.isoformat(), 'account': ACCOUNTS_IN.get(account, account),
                        'category': category, 'type': {'Exp.': 'Expense', 'Income': 'Income'}.get(kind, kind),
                        'note': note or '', 'description': description or '', 'amount': amount, 'currency': currency}
            result.append(item)
        return result
    except (UnicodeDecodeError, csv.Error, BadZipFile, OSError, KeyError, ParseError, InvalidFileException) as exc:
        raise ValueError('Invalid backup file.') from exc