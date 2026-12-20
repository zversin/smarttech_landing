from datetime import date, datetime
import importlib.util
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

spec = importlib.util.spec_from_file_location('update_intant', Path(__file__).with_name('update-intant.py'))
updater = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updater)


def workbook(items, *, date_text='20 декабря 2026 г.', currency='Казахстанский теңге', transform=None):
    rows = [
        {'A': 'Дата:', 'D': date_text},
        {'A': 'Валюта:', 'D': currency},
        {'A': 'Товар', 'S': 'Артикул', 'AX': 'Интернет - Магазин'}
    ]
    for item in items.values():
        if 'supplierSku' in item:
            rows.append({'A': item['model'], 'S': item['supplierSku'], 'AX': str(item['price'])})
    if transform:
        rows = transform(rows)
    root = ET.Element('worksheet', xmlns=updater.NS['m'])
    sheet = ET.SubElement(root, 'sheetData')
    for index, values in enumerate(rows, 1):
        row = ET.SubElement(sheet, 'row', r=str(index))
        for column, value in values.items():
            cell = ET.SubElement(row, 'c', r=f'{column}{index}', t='inlineStr')
            ET.SubElement(ET.SubElement(cell, 'is'), 't').text = value
    buffer = BytesIO()
    with ZipFile(buffer, 'w') as archive:
        archive.writestr('xl/worksheets/sheet1.xml', ET.tostring(root))
    return buffer.getvalue()


def card(item, *, stock='>10 шт', amount=None, code=None):
    if amount is None:
        amount = f'{item["price"]:,}'.replace(',', '\u00a0') + ' KZT'
    code = code or updater.card_info(item)[1]
    return (f'<h1>Hikvision {item["model"]}</h1><p>Доступность: {stock}</p>'
            f'<p>{amount}</p>Экономия: 0 KZT Рейтинг: Описание '
            f'<dt>Артикул производителя</dt><dd>{code}</dd>'
            'Подарки Рекомендуемые товары В наличии 1 000 KZT').encode()


class SupplierChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'intant.mjs'
        self.now = datetime(2026, 12, 20, 12, tzinfo=ZoneInfo('Asia/Almaty'))
        self.state = updater.load_snapshot()
        self.state.update(checkedAt='2026-11-10T17:26:00+05:00', priceListDate='2026-11-10')
        self.items = self.state['items']
        for key, item in self.items.items():
            self.items[key] = {k: v for k, v in item.items()
                               if k in {'model', 'supplierSku', 'source', 'manufacturerSku', 'price'}}
        self.items['bracket3'] = dict(updater.REPLACEMENT_BRACKET, price=21354)
        self.ml = self.items['barrierML']
        self.ml.update(price=259740, supplierSku='INT0000010880')
        self.ml_url = updater.card_info(self.ml)[0]
        self.cards = {updater.card_info(item)[0]: card(item) for item in self.items.values()}
        self.write_state()

    def write_state(self):
        self.path.write_text('export default ' + json.dumps(self.state) + ';\n', encoding='utf-8')

    def refresh(self, data=None, **kwargs):
        if data is None:
            data = workbook(self.items)
        result = updater.refresh(self.path, workbook=data, now=self.now,
                                 fetch=kwargs.pop('fetch', self.cards.__getitem__), **kwargs)
        self.saved = updater.load_snapshot(self.path)
        self.summary = updater.report(self.saved, *result)
        return self.saved['items']

    def missing_ml(self):
        def change(rows):
            rows[3]['AX'] = '18100'
            return [row for row in rows if row.get('S') != 'INT0000010880']
        return workbook(self.items, transform=change)

    def test_exact_skus_and_header_selected_retail_column(self):
        prices, day, issues, _ = updater.workbook_prices(workbook(self.items), self.items, self.now.date())
        self.assertEqual(day, date(2026, 12, 20))
        self.assertEqual(issues, {})
        self.assertEqual(prices, {k: i['price'] for k, i in self.items.items() if 'supplierSku' in i})

    def test_missing_ml_uses_exact_card_and_keeps_sku(self):
        self.assertIn('hikvision-ds-tmg320-ml-b-', self.ml_url)
        self.assertEqual(updater.card_info(self.ml)[1], '315102912')
        self.cards[self.ml_url] = card(self.ml, amount='260 000 KZT 260 000 KZT', stock='В наличии')
        item = self.refresh(self.missing_ml())['barrierML']
        self.assertEqual(item['priceSource'], self.ml_url)
        self.assertEqual(item['supplierSku'], 'INT0000010880')
        self.assertEqual(item['price'], 260000)
        self.assertEqual(self.saved['status'], 'complete')
        self.assertIn('14 из 14', self.summary)

    def test_out_of_stock_keeps_old_date_and_updates_others(self):
        self.cards[self.ml_url] = card(self.ml, stock='«нет в наличии»', amount='259 740 KZT 259 740 KZT')
        items = self.refresh(self.missing_ml(), force=True)
        self.assertEqual(items['camera']['price'], 18100)
        self.assertEqual(items['barrierML']['availability'], 'out_of_stock')
        self.assertEqual(items['barrierML']['priceStatus'], 'unverified')
        self.assertEqual(items['barrierML']['price'], 259740)
        self.assertEqual(items['barrierML']['lastVerifiedAt'], self.state['checkedAt'])
        self.assertEqual(self.saved['unconfirmedItems'], ['barrierML'])
        self.assertEqual(self.saved['status'], 'partial')
        self.assertIn('13 из 14', self.summary)
        self.assertIn('Цена не подтверждена', self.summary)
        self.assertIn('2026-11-10', self.summary)

    def test_recheck_does_not_redate_estimate_and_recovers_from_xlsx(self):
        self.cards[self.ml_url] = card(self.ml, stock='уточняйте')
        self.refresh(self.missing_ml())
        item = self.refresh(self.missing_ml(), force=True)['barrierML']
        self.assertEqual(item['lastVerifiedAt'], self.state['checkedAt'])
        self.assertEqual(item['availability'], 'unknown')
        self.cards[self.ml_url] = card(self.ml, amount='200 000 KZT')
        item = self.refresh()['barrierML']
        self.assertEqual((item['price'], item['priceSource']), (259740, 'xlsx'))
        self.assertEqual(item['lastVerifiedAt'], self.now.isoformat())
        self.assertNotIn('reason', item)
        self.assertEqual(self.saved['unconfirmedItems'], [])

    def test_bad_card_cannot_confirm_ml(self):
        valid = card(self.ml, amount='999 999 KZT')
        for bad in [valid.replace(b'ML/B', b'LL/B'), valid.replace(b'ML/B', b'ML/B2'),
                    valid.replace(b'315102912', b'315102914'), valid.replace(b'315102912', b''),
                    valid.replace(b'<dt>', '<h2>С этим товаром покупают</h2><dt>'.encode()),
                    valid + b'<h1>Other</h1>', b'\xff', b'<h1>404</h1>',
                    card(self.ml, amount='По запросу'), card(self.ml, amount='0 KZT'),
                    card(self.ml, amount='259 740 USD'), card(self.ml, amount='-250 KZT'),
                    card(self.ml, amount='-259 740 KZT'), card(self.ml, amount='1 23 KZT'),
                    card(self.ml, amount='100 KZT 100 KZT 200 KZT')]:
            with self.subTest(card=bad):
                self.cards[self.ml_url] = bad
                item = self.refresh(self.missing_ml())['barrierML']
                self.assertEqual((item['priceStatus'], item['price']), ('unverified', 259740))

    def test_related_product_price_is_not_used(self):
        html = '<h1>DS-K3G411LX-R/Pg-Dm55</h1><p>543 456 KZT</p><p>Описание</p><p>1 000 KZT</p>'.encode()
        self.assertEqual(updater.product_offer(html, 'DS-K3G411LX-R/Pg-Dm55')[0], 543456)
        self.assertIsNone(updater.product_offer(html.replace(b'543 456 KZT', b''), 'DS-K3G411LX-R/Pg-Dm55')[0])
        with self.assertRaises(ValueError):
            updater.product_offer(html, 'DS-K3G301LX-R/Pg-Dm55')

    def test_duplicate_or_changed_model_is_isolated(self):
        def duplicate(rows):
            return rows + [rows[-1]]
        def wrong_model(rows):
            rows[-1]['A'] = 'Hikvision DS-TMG320-ML/B2'
            return rows
        for transform, reason in [(duplicate, 'duplicate_sku'), (wrong_model, 'model_mismatch')]:
            items = self.refresh(workbook(self.items, transform=transform))
            self.assertEqual(items['barrierML']['reason'], reason)
            self.assertEqual(items['camera']['priceStatus'], 'verified')

    def test_secondary_item_fallback_for_invalid_price(self):
        def change(rows):
            rows[3]['AX'] = '0'
            return rows
        camera = self.items['camera']
        self.cards[updater.card_info(camera)[0]] = card(camera, amount='17 000 KZT')
        self.assertEqual(self.refresh(workbook(self.items, transform=change))['camera']['price'], 17000)

    def test_workbook_stock(self):
        def stock(rows):
            rows[2]['Y'] = 'Наличие'
            rows[3]['Y'] = '0'
            rows[-1]['Y'] = '2'
            return rows
        del self.cards[self.ml_url]
        items = self.refresh(workbook(self.items, transform=stock))
        self.assertEqual(items['barrierML']['availability'], 'in_stock')
        self.assertEqual(items['camera']['availability'], 'out_of_stock')
        self.assertEqual(items['camera']['priceStatus'], 'unverified')

    def test_card_timeout_does_not_block_workbook(self):
        def fail(url):
            raise TimeoutError('supplier unavailable')
        items = self.refresh(self.missing_ml(), fetch=fail)
        self.assertEqual(items['camera']['price'], 18100)
        self.assertEqual(items['camera']['availability'], 'unknown')
        self.assertEqual(items['turnstile']['priceStatus'], 'unverified')
        self.assertEqual(items['barrierML']['reason'], 'card_unavailable')
        self.assertIn('наличие не подтверждено', self.summary)

    def test_second_card_wrong_model_does_not_block_others(self):
        self.cards[self.items['turnstile']['source']] = card(self.ml)
        items = self.refresh()
        self.assertEqual(items['turnstile']['reason'], 'card_model_mismatch')
        self.assertEqual(self.saved['unconfirmedItems'], ['turnstile'])

    def test_bracket_replacement_requires_exact_available_card(self):
        new = self.items['bracket3']
        self.items['bracket3'] = {'model': 'DS-KAB6-ZU3', 'supplierSku': 'INT0000010785', 'price': 41106}
        self.write_state()
        for bad in [card(new, code='305701218'), card(new, stock='нет в наличии'),
                    card(new).replace(b'ZU1', b'ZU10')]:
            self.cards[new['source']] = bad
            item = self.refresh()['bracket3']
            self.assertEqual((item['model'], item['price']), ('DS-KAB6-ZU3', 41106))
            self.assertEqual(item['priceStatus'], 'unverified')
        self.cards[new['source']] = card(new)
        item = self.refresh()['bracket3']
        self.assertEqual((item['model'], item['price']), ('DS-KAB6-ZU1', 21354))

    def test_invalid_prices_are_rejected(self):
        for price in ['0', '-1', 'NaN', '1.5', 'По запросу', '100000000']:
            with self.subTest(price=price), self.assertRaises(ValueError):
                updater.positive_price(price)

    def test_stale_future_foreign_currency_bad_header_or_corrupt_workbook(self):
        original = self.path.read_bytes()
        for data in [workbook(self.items, date_text='19 декабря 2026 г.'),
                     workbook(self.items, date_text='21 декабря 2026 г.'),
                     workbook(self.items, currency='USD'), workbook(self.items, transform=lambda r: r[:2]),
                     b'broken']:
            with self.assertRaises((ValueError, BadZipFile)):
                self.refresh(data, force=True, fetch=lambda _: self.fail('invalid workbook accepted'))
            self.assertEqual(self.path.read_bytes(), original)

    def test_expired_card_price(self):
        self.cards[self.ml_url] = card(self.ml, amount='300 000 KZT Цена актуальна до 19.12.2026')
        self.assertEqual(self.refresh(self.missing_ml())['barrierML']['reason'], 'expired_price')

    def test_stale_http_response_checked_before_parsing(self):
        with patch.object(updater, 'urlopen') as open_url:
            response = open_url.return_value.__enter__.return_value
            response.status, response.url = 200, self.ml_url
            response.headers = {'Date': 'Tue, 10 Nov 2026 07:00:00 GMT'}
            with patch.object(updater, 'datetime') as clock:
                clock.now.return_value = self.now
                with self.assertRaisesRegex(ValueError, 'stale_card'):
                    updater.download(self.ml_url)
            response.read.assert_not_called()

    def test_missing_card_mapping(self):
        with patch.dict(updater.CARDS, {}, clear=True):
            items = self.refresh(self.missing_ml())
        self.assertEqual(items['barrierML']['reason'], 'no_card')
        self.assertEqual(items['camera']['price'], 18100)

    def test_http_freshness(self):
        today = 'Sun, 20 Dec 2026 07:00:00 GMT'
        updater.check_card_date({'Date': today, 'Age': '60'}, self.now)
        for headers in [{}, {'Date': 'Sat, 19 Dec 2026 12:00:00 GMT'}, {'Date': today, 'Age': '86400'},
                        {'Date': today, 'Age': 'bad'}, {'Date': 'Sun, 20 Dec 2026 08:00:00 GMT'}]:
            with self.subTest(headers=headers), self.assertRaises(ValueError):
                updater.check_card_date(headers, self.now)

    def test_unchanged_prices_do_not_rewrite_without_force(self):
        self.refresh()
        original = self.path.read_bytes()
        self.now = self.now.replace(hour=13)
        self.refresh()
        self.assertEqual(self.path.read_bytes(), original)
        self.refresh(force=True)
        self.assertNotEqual(self.path.read_bytes(), original)

    def test_zero_verified_preserves_snapshot(self):
        original = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, 'No prices verified'):
            self.refresh(workbook({}), fetch=lambda _: b'')
        self.assertEqual(self.path.read_bytes(), original)

    def test_failed_atomic_replace_preserves_snapshot(self):
        original = self.path.read_bytes()
        with patch.object(Path, 'replace', side_effect=OSError('disk error')), self.assertRaises(OSError):
            self.refresh()
        self.assertEqual(self.path.read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
