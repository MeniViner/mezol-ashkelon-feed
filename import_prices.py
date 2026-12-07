"""Build the list of Ashkelon branches and their package and per-kilogram prices."""
import argparse
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import gzip
import html
import json
import math
import os
from zipfile import BadZipFile
from carrefour_archive import archived_files
from collector_http import SafeClient, Budget, public_url
from collector_payload import bounded_gzip, unpack
from collector_contract import observation, success, failure, fingerprint
import re
import time
from urllib.error import URLError
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen
import xml.etree.ElementTree as ET

import shufersal_source
from shufersal_source import CHAIN, PORTAL, TZ, latest_file

CARREFOUR = '7290055700007'
BASE = 'https://prices.carrefour.co.il/'
TARGET = Path('ashkelon.json.gz')


HTTP = SafeClient({'prices.carrefour.co.il', 'prices.shufersal.co.il',
                   'pricesprodpublic.blob.core.windows.net', 'www.over.org.il',
                   'pub-63c02556dabd4956af9500eb8fe7198c.r2.dev'}, Budget(requests=120, bytes_limit=35_000_000))


def retry(call, arg):
    # Transport owns the bounded retry policy; do not multiply retries here.
    return call(arg)


def download(url):
    return HTTP.get(url).raise_for_status().content


def shufersal_directory():
    listing = download(PORTAL + '?catID=5&storeId=0').decode('utf-8-sig')
    urls = [html.unescape(url) for url in re.findall(r'href="([^"]+)"', listing)
            if url.startswith('https://pricesprodpublic.blob.core.windows.net/stores/Stores' + CHAIN)]
    return ET.fromstring(unpack(download(max(urls)))), latest_file


def carrefour_directory():

    page = download(BASE).decode('utf-8-sig')
    day = re.search(r"const path = '(\d{8})'", page)[1]
    files = json.JSONDecoder().raw_decode(page.split('const files = ', 1)[1])[0]
    names = [f['name'] for f in files]
    return carrefour_files(names, lambda name: download(BASE + day + '/' + name))


def carrefour_files(names, read):
    root_name = max(n for n in names if re.fullmatch(r'Stores' + CARREFOUR + r'-\d+-\d{8}-\d{6}\.xml', n))
    def price_file(number):
        matching = [n for n in names if re.fullmatch(rf'PriceFull{CARREFOUR}-\d+-{number:03d}-\d{{8}}-\d{{6}}\.gz', n)]
        name = max(matching, key=lambda n: n[-18:-3])
        def fetch(): return read(name)
        fetch.source_url = getattr(read, 'source_url', BASE)
        return name, fetch
    return ET.fromstring(unpack(read(root_name))), price_file



def retail_code(code):
    if len(code) not in (8, 12, 13, 14):
        return False
    # Locally assigned variable-weight and retailer codes must stay chain-specific.
    if code.startswith(('02', '2')):
        return False
    return (sum(int(ch) * (3 if i % 2 == 0 else 1)
                for i, ch in enumerate(reversed(code[:-1]))) + int(code[-1])) % 10 == 0


def branch_directory(chain, root):
    if root.findtext('ChainID') != chain:
        raise ValueError('Unexpected chain in directory')
    branches = {}
    all_ids = {int(s.findtext('StoreID')) for s in root.findall('.//Store') if (s.findtext('StoreID') or '').isdigit()}
    legacy_counts = {}
    for s in root.findall('.//Store'):
        match = re.search(r'\((\d{3})\d\)\s*$', s.findtext('StoreName', ''))
        if match: legacy_counts[int(match[1])] = legacy_counts.get(int(match[1]), 0) + 1
    for sub in root.findall('.//SubChain'):
        for entry in sub.findall('.//Store'):
            if entry.findtext('City', '').strip() not in ('7100', 'אשקלון'):
                continue
            number = int(entry.findtext('StoreID'))
            store_id = (100000 if chain == CHAIN else 200000) + number
            parent = 'שופרסל' if chain == CHAIN else 'קרפור'
            if number in branches:
                raise ValueError('Duplicate branch identity')
            branches[number] = dict(id=store_id, name=' '.join(entry.findtext('StoreName').split()),
                                    chain=(sub.findtext('SubChainName') if chain == CHAIN else parent) or parent,
                                    subChainId=int(sub.findtext('SubChainID')), parent=parent, city='אשקלון', address=(entry.findtext('Address') or '').strip() + ', אשקלון')
            if chain == CARREFOUR:
                match = re.search(r'\((\d{3})\d\)\s*$', entry.findtext('StoreName', ''))
                if match and int(match[1]) not in all_ids and legacy_counts[int(match[1])] == 1:
                    branches[number]['identityBinding'] = {'xmlStore': int(match[1]), 'basis': 'official_stores_name'}
    if not branches:
        raise ValueError('Empty Ashkelon directory')
    return branches


class IdentityMismatch(ValueError):
    pass


def weighted_quote(item):
    """Accept only a full kilogram price with an explicit seller-declared weight basis."""
    value = lambda field: (item.findtext(field) or '').strip()
    unit = re.sub(r"[\s\"״'׳.]", '', value('UnitQty')).lower()
    if value('bIsWeighted').lower() not in ('1', 'true') or unit not in ('קג', 'קילוגרם', 'קילוגרמים', 'kg'):
        return None
    try:
        quantity = Decimal(value('Quantity'))
        price = Decimal(value('ItemPrice'))
        if quantity != 1 or not price.is_finite() or price <= 0:
            return None
        cents = int((price * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        return None
    code, name = value('ItemCode'), value('ItemName')
    if not code.isdigit() or not name or cents < 1:
        return None
    return code, [name, 1, 'קילוגרם', value('ManufactureName'), cents, value('PriceUpdateTime')[:10]]


def price_rows(chain, number, url, sub_chain=None, binding=None, observed=None):
    data = url() if callable(url) else download(url)
    if observed is not None:
        success(observed, 'download', bytes=len(data))
        observed['rawSha256'] = fingerprint(data)
        observed['fetchedAt'] = datetime.now(TZ).isoformat()
        observed['_stage'] = 'decompression'
    raw = unpack(data)
    if observed is not None:
        success(observed, 'decompression', bytes=len(raw))
        observed['_stage'] = 'parsing'
    root = ET.fromstring(raw)
    if observed is not None:
        success(observed, 'parsing')
        observed['_stage'] = 'identity'
    xml_number = int(root.findtext('StoreID'))
    allowed_number = number if xml_number == number else ((binding or {}).get('xmlStore') if chain == CARREFOUR else None)
    if (root.findtext('ChainID') != chain or xml_number != allowed_number or
            sub_chain is not None and int(root.findtext('SubChainID')) != sub_chain):
        raise IdentityMismatch('Unexpected price file identity')
    items, weights = {}, {}
    for item in root.iter('Item'):
        def field(key):
            return (item.findtext(key) or '').strip()
        code, title = field('ItemCode'), field('ItemName')
        if field('bIsWeighted').lower() in ('1','true'):
            row = weighted_quote(item)
            if row:
                key = chain + '-' + row[0]
                if key in weights:
                    raise ValueError('Duplicate per-kilogram price')
                weights[key] = row[1]
            continue
        if not code.isdigit() or not title or field('bIsWeighted') != '0':
            continue
        try:
            price = Decimal(field('ItemPrice'))
            quantity = float(field('Quantity') or 0)
        except (InvalidOperation, ValueError):
            continue
        if not price.is_finite() or not 0 < price <= 1000000 or not math.isfinite(quantity) or not 0 <= quantity <= 1e7:
            continue
        key = code if field('ItemType') == '1' and retail_code(code) else chain + '-' + code
        if key in items:
            raise ValueError('Duplicate price')
        items[key] = [title, quantity, field('UnitQty'), field('ManufactureName'),
                      int((price * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP)), field('PriceUpdateTime')[:10]]
    if not items:
        raise ValueError('Empty full price file')
    if observed is not None:
        success(observed, 'identity', storeId=number, gln=chain, rows=len(items)+len(weights))
        observed['completedAt'] = datetime.now(TZ).isoformat()
    return items, weights


def publish(target=TARGET, *, only=None):
    target.parent.mkdir(parents=True, exist_ok=True)
    shufersal_source.HTTP = HTTP  # one request budget for listings and files
    previous = json.loads(bounded_gzip(target.read_bytes())) if target.exists() else {'stores': [], 'rows': []}
    old = {s['id']: s for s in previous['stores']}
    by_branch = {sid: {} for sid in old}
    by_weight = {sid: {} for sid in old}
    for key_type, destination in [('rows', by_branch), ('weights', by_weight)]:
        for key, name, qty, unit, maker, quotes in previous.get(key_type, []):
            for sid, price, date, *label in quotes:
                destination[sid][key] = [label[0] if label else name, qty, unit, maker, price, date]

    stores = {}
    problems = []
    observations = []
    checked = datetime.now(TZ).isoformat(timespec='seconds')
    errors = (URLError, OSError, TimeoutError, EOFError, ValueError, TypeError, KeyError, IndexError, BadZipFile, ET.ParseError)
    def retain(branch, reason):
        sid = branch['id']
        prior = old.get(sid, {})
        if prior.get('subChainId') != branch.get('subChainId'):
            prior = {}
        store = {**prior, **branch, 'checkedAt': checked}
        if store.get('verifiedAt'):
            store['refreshWarning'] = reason
        else:
            store['unavailable'] = reason
        stores[sid] = store

    archive_handles = []
    for chain, directory in [(CHAIN, shufersal_directory), (CARREFOUR, carrefour_directory)]:
        parent = 'שופרסל' if chain == CHAIN else 'קרפור'
        if only is not None and chain not in only:
            stores.update((sid, store) for sid, store in old.items() if store['parent'] == parent)
            continue
        source = 'retailer'
        try:
            try:
                root, locate = directory()
            except errors as direct_error:
                row = observation(chain, 'retailer', BASE if chain == CARREFOUR else PORTAL)
                failure(row, 'listing', direct_error)
                observations.append(row)
                if chain != CARREFOUR: raise
                names, read = archived_files(HTTP)
                archive_handles.append(read)
                root, locate = carrefour_files(names, read)
                source = 'over.org.il'
            branches = branch_directory(chain, root)
        except errors as exc:
            row = observation(chain, source)
            failure(row, 'listing', exc)
            observations.append(row)
            problems.append(f'{parent} directory ({type(exc).__name__})')
            for branch in old.values():
                if branch['parent'] == parent:
                    retain(branch, 'מדריך הרשת לא היה זמין בבדיקה האחרונה')
            continue
        observed = {b['id'] for b in branches.values()}
        for branch in old.values():
            if branch['parent'] == parent and branch['id'] not in observed:
                retain(branch, 'הסניף חסר במדריך הרשת האחרון')
                problems.append(f"{branch['id']} absent from directory")
        for number, branch in branches.items():
            sid = branch['id']
            prior = old.get(sid, {})
            observed = observation(chain, source, BASE if chain == CARREFOUR else PORTAL)
            observed['storeId'] = sid
            observed['_stage'] = 'listing'
            try:
                filename, url = retry(locate, number)
                observed['file'] = filename
                observed['url'] = public_url(getattr(url, 'source_url', url if isinstance(url, str) else BASE))
                success(observed, 'listing')
                observed['_stage'] = 'download'
                stamp = datetime.strptime(filename[-18:-3], '%Y%m%d-%H%M%S').replace(tzinfo=TZ).isoformat()
                if datetime.fromisoformat(stamp) > datetime.now(TZ) + timedelta(minutes=15):
                    raise ValueError('Future full file')
                if stamp < prior.get('verifiedAt', '') or stamp == prior.get('verifiedAt') and prior.get('retrievedFrom') == 'retailer' and source != 'retailer':
                    raise ValueError('Older full file')
                if prior.get('file') != filename or prior.get('retrievedFrom') != source or not by_branch.get(sid) or 'weightCount' not in prior:
                    by_branch[sid], by_weight[sid] = price_rows(chain, number, url, branch.get('subChainId'), branch.get('identityBinding'), observed)
                observed['decision'] = 'accepted' if observed.get('rawSha256') else 'retained'
                stores[sid] = {**branch, 'verifiedAt': stamp, 'file': filename,
                               'productCount': len(by_branch[sid]), 'weightCount': len(by_weight[sid]), 'checkedAt': checked, 'retrievedFrom': source,
                               'sourceEffectiveAt': stamp, 'observedAt':checked, 'identityStatus':'verified',
                               'rawSha256':observed.get('rawSha256', prior.get('rawSha256'))}
            except IdentityMismatch as exc:
                failure(observed, 'identity', exc)
                retain(branch, 'מזהה הסניף במחירון שונה מהמזהה במדריך הרשת')
                if prior.get('verifiedAt'):
                    problems.append(f'{sid} identity mismatch')
            except errors as exc:
                failure(observed, observed['_stage'], exc)
                retain(branch, 'לא ניתן היה לאמת מחירון בבדיקה האחרונה')
                problems.append(f'{sid} ({type(exc).__name__})')
            finally:
                observed.pop('_stage', None)
                observations.append(observed)
    for handle in archive_handles: handle.close()
    target.with_suffix('.observations.json').write_text(json.dumps({'schemaVersion':1, 'observations':observations}, ensure_ascii=False))
    if {s['parent'] for s in stores.values() if s.get('verifiedAt')} != {'שופרסל', 'קרפור'}:
        raise ValueError('No usable baseline for both retailers')
    def compact(tables, include_label):
        rows = {}
        for sid, store in stores.items():
            if not store.get('verifiedAt'):
                continue
            for key, (title, qty, unit, maker, price, date) in tables.get(sid, {}).items():
                row = rows.setdefault(key, [key, title, qty, unit, maker, []])
                quote = [sid, price, date]
                if include_label and title != row[1]:
                    quote.append(title)
                row[-1].append(quote)
        return list(rows.values())
    rows = compact(by_branch, False)
    payload = dict(stores=list(stores.values()), rows=rows, weights=compact(by_weight, True))
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, delete=False) as output:
        output.write(gzip.compress(data, mtime=0))
    Path(output.name).replace(target)
    print(f'{len(stores)} branches, {len(rows)} codes. Checked {checked}', flush=True)
    for problem in problems:
        print('Using previous data where available:', problem)
    return problems


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=TARGET)
    args = parser.parse_args()
    raise SystemExit(2 if publish(args.output) else 0)
