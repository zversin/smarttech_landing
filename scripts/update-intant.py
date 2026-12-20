#!/usr/bin/env python3
"""Refresh INTANT prices atomically. Isolate item failures and retain dated estimates."""

import argparse
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
import hashlib
from html.parser import HTMLParser
from http.client import HTTPException
from io import BytesIO
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET
from zipfile import ZipFile
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT = ROOT / 'pricing/intant.mjs'
NS = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
MONTHS = ['января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
          'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря']
REPLACEMENT_BRACKET = {
    'model': 'DS-KAB6-ZU1',
    'manufacturerSku': '305700814',
    'source': ('https://intant.kz/catalog/sistemy-kontrolya-i-upravleniya-dostupom/'
               'hikvision-ds-kab6-zu1-kroshteyn-turniketa-dlya-terminalov-dostupa/'),
    'price': None,
}


# Exact model -> (manufacturer SKU when established, path relative to catalog).
# Explicit item sources already in the snapshot take precedence.
CARDS = {
    'THC-T150-P (2.8 мм)': (None,
        'sistemy-videonablyudeniya/videokamery/hilook-thc-t150-p-2-8-mm-5-mp-exir-videokamera/'),
    'DVR-204G-M1/T': ('300229565',
        'sistemy-videonablyudeniya/videoregistratory/tvi-videoregistratory/hilook-dvr-204g-m1-t-4-kanalnyy-videoregistrator/'),
    'DS20HKVS-VX1': ('345300001',
        'sistemy-videonablyudeniya/sistemy-khraneniya-dannykh/hikvision-ds20hkvs-vx1-2tb-5400-3-5-sata-zhestkiy-disk/'),
    'DS40HKVS-VX1': ('345300002',
        'sistemy-videonablyudeniya/sistemy-khraneniya-dannykh/ds40hkvs-vx1-4tb-5400-3-5-sata-zhestkiy-disk/'),
    'DS-K1T341CM': ('302919015',
        'sistemy-kontrolya-i-upravleniya-dostupom/biometricheskie-skud/hikvision-ds-k1t341cm-terminal-dostupa-s-raspoznavaniem-lits/'),
    'DS-KAW50-1N': ('305300637',
        'sistemy-kontrolya-i-upravleniya-dostupom/hikvision-ds-kaw50-1n-istochnik-pitaniya-dlya-oborudovaniya-domofony-skud-okhrannye-sistemy/'),
    'DS-KAB34X-S1': ('305701214',
        'sistemy-kontrolya-i-upravleniya-dostupom/biometricheskie-skud/aksessuary-dlya-biometricheskikh-skud/hikvision-ds-kab34x-s1-zashchitnyy-kozyrek-dlya-terminalov-dostupa-seriy-ds-k1t341a-c-i-ds-k1t342/'),
    'DS-3E0326P-E/M(C)': ('301802544',
        'telekommunikatsionnoe-oborudovanie/kommutatory-i-komplektuyushchie/neupravlyaemye/hikvision-ds-3e0326p-e-m-c-poe-svitch-24-portovyy-aktsiya/'),
    'DS-KH6110-WE1 (Black)': ('305304458',
        'sistemy-kontrolya-i-upravleniya-dostupom/domofoniya/hikvision-ds-kh6110-we1-videodomofon-4-3-tsvetnoy-tft-ekran/'),
    'DS-KAB6-ZU2': ('305701218',
        'sistemy-kontrolya-i-upravleniya-dostupom/turnikety-ograzhdenie-kalitki-kartopriemniki/aksessuary-dlya-turniketov/hikvision-ds-kab6-zu2-kroshteyn-turniketa-dlya-terminalov-dostupa/'),
    'DS-K3G411LX-R/Pg-Dm55': ('314615243',
        None),
    'DS-TMG320-ML/B': ('315102912',
        'sistemy-kontrolya-i-upravleniya-dostupom/avtomatika-dlya-vorot-i-proezda/shlagbaumy/hikvision-ds-tmg320-ml-b-barrier-body-shlagbaum-avtomaticheskiy-tumba/'),
}


def load_snapshot(path=SNAPSHOT):
    text = path.read_text(encoding='utf-8')
    if not text.startswith('export default ') or not text.rstrip().endswith(';'):
        raise ValueError('Unexpected supplier snapshot format')
    return json.loads(text[len('export default '):].rstrip().removesuffix(';'))


def check_card_date(headers, now):
    """Date and Age bound HTTP freshness, not the supplier's last price change."""
    try:
        issued = parsedate_to_datetime(headers.get('Date', ''))
        age = int(headers.get('Age', '0'))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError('invalid_http_date') from exc
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if (issued.tzinfo is None or issued.astimezone(now.tzinfo).date() != now.date()
            or issued > now + timedelta(minutes=5)
            or not 0 <= age <= (now - midnight).total_seconds()):
        raise ValueError('stale_card')


def download(url):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname not in {'intant.kz', 'bitrix.intant.kz'}:
        raise ValueError('Supplier URL must use an official INTANT HTTPS host')
    card = parsed.hostname == 'intant.kz'
    request = Request(url, headers={'User-Agent': 'SmartTech-public-price-check/1.0',
                                    'Cache-Control': 'no-cache'})
    with urlopen(request, timeout=12 if card else 90) as response:
        final = urlsplit(response.url)
        if final.scheme != 'https' or final.hostname not in {'intant.kz', 'bitrix.intant.kz'}:
            raise ValueError('Unexpected supplier redirect')
        if card:
            if final.hostname != 'intant.kz' or response.status != 200:
                raise ValueError('unexpected_card_response')
            check_card_date(response.headers, datetime.now(ZoneInfo('Asia/Almaty')))
        data = response.read(80 * 1024 * 1024 + 1)
        if len(data) > 80 * 1024 * 1024:
            raise ValueError('Supplier response exceeds expected size')
        return data


def normalize(value):
    return re.sub(r'\s+', '', value).casefold()


def positive_price(value):
    try:
        number = Decimal(str(value).replace('\u00a0', '').replace(' ', ''))
    except InvalidOperation as exc:
        raise ValueError(f'Invalid supplier price: {value!r}') from exc
    if not number.is_finite() or number != number.to_integral_value() or not 0 < number < 100_000_000:
        raise ValueError(f'Expected a positive integer KZT price, got {value!r}')
    return int(number)


def parse_date(text):
    match = re.fullmatch(r'(\d{1,2})\s+(\S+)\s+(\d{4})\s+г\.', text.strip())
    if not match or match[2] not in MONTHS:
        raise ValueError(f'Unrecognized price-list date: {text!r}')
    return date(int(match[3]), MONTHS.index(match[2]) + 1, int(match[1]))


def matches_model(model, title):
    pattern = r'\s*'.join(re.escape(part) for part in model.split())
    return bool(re.search(r'(?<![\w./-])' + pattern + r'(?![\w./-])', title, re.I))


def stock_status(value):
    value = value.casefold().strip(' «»"')
    if re.fullmatch(r'нет (?:в наличии|на складе)|отсутствует|под заказ|0(?:\s*шт\.?)?', value):
        return 'out_of_stock'
    if re.fullmatch(r'в наличии|осталось мало|мало|много|>?\s*[1-9]\d*(?:\s*шт\.?)?', value):
        return 'in_stock'
    return 'unknown'


def workbook_prices(data, items, today):
    """Find the retail column, exact supplier SKUs, models, currency and date."""
    wanted = {item['supplierSku']: (key, item) for key, item in items.items() if 'supplierSku' in item}
    if len(wanted) != sum('supplierSku' in item for item in items.values()):
        raise ValueError('Duplicate supplier SKUs in configured bill of materials')
    found, dates, seen = {}, set(), set()
    issues, stocks = {}, {}
    with ZipFile(BytesIO(data)) as archive:
        xml_files = [x for x in archive.infolist() if x.filename.endswith('.xml')]
        if any(x.file_size > 64 * 1024 * 1024 for x in xml_files) or sum(x.file_size for x in xml_files) > 128 * 1024 * 1024:
            raise ValueError('Price-list XML exceeds expected size')
        strings = []
        if 'xl/sharedStrings.xml' in archive.namelist():
            shared = ET.fromstring(archive.read('xl/sharedStrings.xml'))
            strings = [''.join(t.text or '' for t in si.findall('.//m:t', NS)) for si in shared]
        for filename in sorted(archive.namelist()):
            if not re.fullmatch(r'xl/worksheets/sheet\d+\.xml', filename):
                continue
            sheet = ET.fromstring(archive.read(filename))
            rows = []
            for row in sheet.findall('.//m:sheetData/m:row', NS):
                values = {}
                for cell in row.findall('m:c', NS):
                    column = re.sub(r'\d+', '', cell.attrib['r'])
                    raw = cell.find('m:v', NS)
                    value = raw.text if raw is not None else ''
                    if cell.attrib.get('t') == 's':
                        value = strings[int(value)]
                    elif cell.attrib.get('t') == 'inlineStr':
                        value = ''.join(t.text or '' for t in cell.findall('.//m:t', NS))
                    values[column] = value or ''
                rows.append(values)
            # Each sheet must identify its own currency, date and column labels.
            currency = [r.get('D') for r in rows if r.get('A') == 'Валюта:']
            sheet_dates = [parse_date(r['D']) for r in rows if r.get('A') == 'Дата:']
            header = next((r for r in rows if r.get('A') == 'Товар'), None)
            if not header or currency != ['Казахстанский теңге'] or len(sheet_dates) != 1:
                raise ValueError(f'Missing date, KZT currency or product header in {filename}')
            dates.update(sheet_dates)
            columns = {normalize(label): col for col, label in header.items() if label}
            try:
                price_col = columns[normalize('Интернет - Магазин')]
                sku_col = columns[normalize('Артикул')]
            except KeyError as exc:
                raise ValueError('Retail-price or supplier-SKU column is missing') from exc
            stock_col = next((columns[c] for c in ('наличие', 'остаток', 'доступность') if c in columns), None)
            for row in rows:
                sku = row.get(sku_col)
                if sku not in wanted:
                    continue
                key, item = wanted[sku]
                if key in seen:
                    found.pop(key, None)
                    stocks.pop(key, None)
                    issues[key] = 'duplicate_sku'
                    continue
                seen.add(key)
                if not matches_model(item['model'], row.get('A', '')):
                    issues[key] = 'model_mismatch'
                    continue
                stocks[key] = stock_status(row.get(stock_col, ''))
                try:
                    found[key] = positive_price(row.get(price_col, ''))
                except ValueError:
                    issues[key] = 'invalid_price'
    if len(dates) != 1:
        raise ValueError('Price-list dates disagree between sheets')
    price_date = dates.pop()
    if price_date != today:
        raise ValueError(f'Expected today’s INTANT workbook; supplier date is {price_date}')
    for key, _ in wanted.values():
        if key not in seen:
            issues[key] = 'missing_sku'
    return found, price_date, issues, stocks


class ProductText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.in_h1 = False
        self.heading_start = None
        self.headings = []
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style'}:
            self.hidden += 1
        if tag == 'h1':
            if self.heading_start is not None:
                raise ValueError('ambiguous_heading')
            self.heading_start = len(self.text)
            self.in_h1 = True

    def handle_endtag(self, tag):
        if tag in {'script', 'style'}:
            self.hidden = max(0, self.hidden - 1)
        if tag == 'h1':
            self.in_h1 = False

    def handle_data(self, value):
        if not self.hidden and value.strip():
            self.text.append(value.strip())
            if self.in_h1:
                self.headings.append(value.strip())


def product_offer(data, model, manufacturer_sku=None, *, today=None):
    parser = ProductText()
    parser.feed(data.decode('utf-8'))
    parser.close()
    if not matches_model(model, ' '.join(parser.headings)):
        raise ValueError('card_model_mismatch')
    product = ' '.join(parser.text[parser.heading_start + len(parser.headings):])
    primary = re.split(r'Подарки|С этим товаром покупают|Самые продаваемые товары|'
                       r'Рекомендуемые товары|Похожие товары|Аналоги', product, maxsplit=1, flags=re.I)[0]
    if manufacturer_sku:
        codes = re.findall(r'Артикул производителя\s*:?\s*(\d+)(?![\w./-])', primary, re.I)
        if codes != [manufacturer_sku]:
            raise ValueError('manufacturer_mismatch')
    offer = re.split(r'Рейтинг\s*:|Описание|Экономия\s*:', primary, maxsplit=1, flags=re.I)[0]
    stock = 'unknown'
    if len(re.findall(r'Доступность\s*:', offer, re.I)) == 1:
        match = re.search(r'Доступность\s*:\s*[«"]?\s*(нет в наличии|нет на складе|под заказ|'
                          r'в наличии|осталось мало|>?\s*\d+\s*шт)\b', offer, re.I)
        if match:
            stock = stock_status(match[1])
    validity = re.search(r'цен[аы]\s+(?:действительн[аы]|актуальн[аы])\s+до\s+(\S+)', offer, re.I)
    if validity:
        until = datetime.strptime(validity[1].rstrip('.'), '%d.%m.%Y').date()
        if today is None or until < today:
            raise ValueError('expired_price')
    offer = ' '.join(offer.split())
    values = re.findall(r'(?<![\w.,+−-])(?<![\d+−-] )(\d{1,3}(?:\s\d{3})+|\d+)\s+KZT\b', offer, re.I)
    if (not values or len(values) != len(re.findall(r'\bKZT\b', offer, re.I))
            or re.search(r'по запросу|цена от\b|снят с производства|\b(?:USD|RUB|EUR)\b', offer, re.I)):
        return None, stock
    try:
        prices = {positive_price(value) for value in values}
    except ValueError:
        return None, stock
    return (prices.pop() if len(prices) == 1 else None), stock


def card_info(item):
    code, path = CARDS.get(item['model'], (None, None))
    url = item.get('source') or ('https://intant.kz/catalog/' + path if path else None)
    return url, item.get('manufacturerSku', code)


def resolve(item, price, issue, stock, fetch, today):
    """Prefer today's workbook. Never resolve a conflicting identity by guessing."""
    if issue in {'duplicate_sku', 'model_mismatch'}:
        return None, None, 'unknown', issue
    if stock == 'out_of_stock':
        return None, None, stock, 'out_of_stock'
    if price is not None and stock == 'in_stock':
        return price, 'xlsx', stock, None

    url, code = card_info(item)
    card_price, card_stock, problem = None, 'unknown', 'no_card'
    if url:
        if urlsplit(url).netloc != 'intant.kz' or urlsplit(url).scheme != 'https':
            return None, None, 'unknown', 'invalid_card_url'
        try:
            card_price, card_stock = product_offer(fetch(url), item['model'], code, today=today)
            problem = 'ambiguous_or_missing_price' if card_price is None else 'stock_unknown'
        except (OSError, HTTPException):
            problem = 'card_unavailable'
        except ValueError as exc:
            problem = str(exc) if re.fullmatch('[a-z_]+', str(exc)) else 'invalid_card'
    if card_stock == 'out_of_stock':
        return None, None, card_stock, 'out_of_stock'
    if price is not None:
        # A missing availability signal must never imply stock.
        return price, 'xlsx', card_stock, None if card_stock == 'in_stock' else problem
    if card_stock == 'in_stock' and card_price is not None:
        return card_price, url, card_stock, None
    return None, None, card_stock, problem


def refresh(snapshot_path=SNAPSHOT, *, force=False, workbook=None, fetch=download, now=None):
    state = load_snapshot(snapshot_path)
    now = now or datetime.now(ZoneInfo('Asia/Almaty'))
    items = state['items']
    targets = dict(items)
    if items.get('bracket3', {}).get('model') == 'DS-KAB6-ZU3':
        targets['bracket3'] = REPLACEMENT_BRACKET.copy()
    data = workbook if workbook is not None else fetch(state['source'])
    prices, price_date, issues, stocks = workbook_prices(data, targets, now.date())
    changes, pending = [], []
    verified = 0
    dirty = False
    for key, target in targets.items():
        old = items[key]
        price, source, stock, reason = resolve(
            target, prices.get(key), issues.get(key), stocks.get(key, 'unknown'), fetch, now.date())
        if price is None:
            # Never transfer a previous price or its verification date to a new model.
            item = old.copy()
            item.setdefault('lastVerifiedAt', state['checkedAt'])
            item.setdefault('priceSource', old.get('source') or 'xlsx')
            if target['model'] != old['model']:
                reason = f'{target["model"]}: {reason}'
                stock = 'unknown'
            item['priceStatus'] = 'unverified'
        else:
            item = target.copy()
            item.update(price=price, priceSource=source, priceStatus='verified')
            verified += 1
            if old['price'] != price or old['model'] != item['model']:
                changes.append(f'{old["model"]} ({old["price"]:,} ₸) → {item["model"]} ({price:,} ₸)')
        item['availability'] = stock
        item.pop('reason', None)
        if reason:
            pending.append(key)
            item['reason'] = reason
        if item != old:
            dirty = True
        if price is not None:
            item['lastVerifiedAt'] = now.isoformat()
        items[key] = item

    if not verified:
        raise ValueError('No prices verified, refusing to redate the snapshot')
    if dirty or force:
        state.update(checkedAt=now.isoformat(), priceListDate=price_date.isoformat(),
                     sourceSha256=hashlib.sha256(data).hexdigest(),
                     status='partial' if pending else 'complete', unconfirmedItems=pending)
        temporary = snapshot_path.with_suffix('.tmp')
        try:
            temporary.write_text('export default ' + json.dumps(state, ensure_ascii=False, indent=2) + ';\n', encoding='utf-8')
            temporary.replace(snapshot_path)
        finally:
            temporary.unlink(missing_ok=True)
    return changes, verified, price_date


def report(state, changes, count, price_date):
    lines = [f'INTANT, прайс от {price_date}. Подтверждены цены {count} из {len(state["items"])} позиций.']
    for key, item in state['items'].items():
        if item['priceStatus'] == 'unverified':
            message = f'Цена не подтверждена. Сохранено {item["price"]:,} ₸ от {item["lastVerifiedAt"][:10]}'
        elif item['availability'] == 'unknown':
            message = 'Цена из прайса, наличие не подтверждено'
        elif item['priceSource'] != 'xlsx':
            lines.append(f'- {key} ({item["model"]}) — проверено по карточке INTANT.')
            continue
        else:
            continue
        reason = item['reason'].replace('out_of_stock', 'нет в наличии').replace('stock_unknown', 'наличие неизвестно')
        lines.append(f'- {key} ({item["model"]}) — {message} ({reason}).')
    lines.extend(changes or ['Суммы не изменились.'])
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--force', action='store_true', help='Refresh the dated snapshot even if all prices are unchanged')
    parser.add_argument('--xlsx', type=Path, help='Use a downloaded official XLSX; product-page prices are still fetched live')
    parser.add_argument('--summary', type=Path, help='Write an execution summary, outside the published checkout')
    args = parser.parse_args()
    changes, count, price_date = refresh(force=args.force, workbook=args.xlsx.read_bytes() if args.xlsx else None)
    summary = report(load_snapshot(), changes, count, price_date)
    print(summary, end='')
    if args.summary:
        args.summary.write_text(summary, encoding='utf-8')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(f'INTANT update stopped; previous prices preserved: {exc}', file=sys.stderr)
        sys.exit(1)
