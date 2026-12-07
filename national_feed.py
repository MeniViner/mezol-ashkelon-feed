"""Publish a national branch directory and an emergency basket of public shelf prices."""
import json
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode
from collector_http import SafeClient, Budget, SourceError
from collector_contract import observation, success, failure
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo

SOURCE = "https://www.over.org.il/api/prices/"
PAGES = "https://meniviner.github.io/mezol-ashkelon-feed/"
DAY = datetime.now(ZoneInfo("Asia/Jerusalem")).date().isoformat()
# Public grocery GTINs. No shopper lists or account information enter this job.
CODES = """7290004131074 7290004127329 7290000048185 7290116932033 7290004125776
7290000043814 7290116935409 7290000408316 7296082000134 7290116936116 7290003643004
7290000060880 7290000060903 7290000064758 7296073021568 7290000211503 7290003643752
7290003643714 7290001216040 7290019603498 7290018989333 7290005287206 7290000208329
7290000072623 8711000601587 7290000345284 7290000174723 7290002130567 7290116936291
7290000048307""".split()


HOSTS = {'www.over.org.il', 'api.priceil.dev', 'meniviner.github.io'}
HTTP = SafeClient(HOSTS, Budget(requests=160, per_domain=130, bytes_limit=30_000_000,
                               domain_limits={'api.priceil.dev': 12}), timeout=15)


def get(url):
    return HTTP.get(url).raise_for_status().json()


def valid_quote(price, date, source):
    date = str(date or '')[:10]
    try:
        parsed = datetime.strptime(date, '%Y-%m-%d').date()
        amount = Decimal(str(price))
        if not amount.is_finite() or not 0 < amount <= 1_000_000 or date > DAY:
            return None
        cents = int((amount*100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        return [cents, date, source] if cents > 0 else None
    except (ValueError, InvalidOperation):
        return None


def accept_quote(backup, sid, code, quote):
    if not quote: return
    previous = backup[sid].get(code)
    # Legacy quotes contain only a calendar date. Equal dates cannot establish
    # which intraday observation is newer, so preserve the existing quote.
    if not previous or quote[1] > previous[1]:
        backup[sid][code] = quote


def pages(table, **params):
    offset = 0
    for _ in range(40):
        query = urlencode(dict(limit=1000, offset=offset, **params))
        page = get(SOURCE + "table/" + table + "?" + query)
        yield from page["rows"]
        if not page["has_more"] or not page["rows"]:
            break
        offset += len(page["rows"])
    else:
        raise SourceError("pagination_budget", table)


def key(row):
    return "|".join(str(row[field]) for field in ("chain", "sub_chain_id", "store_id"))


def text(value):
    return re.sub(r"[^א-תa-z0-9]", "", str(value or "").lower())


def write(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    temporary.replace(path)


def build_directory(out):
    directory = {}
    columns = "chain,sub_chain_id,store_id,chain_name,store_name,address,city,city_code,store_type"
    entries = list(pages("prices_stores", order="chain,sub_chain_id,store_id", columns=columns))
    cities = {r["city"] for r in entries if r["city_code"] and r["city"] and re.search("[א-ת]",r["city"])}
    def words(value):
        return " ".join(re.findall(r"[א-תa-z0-9]+", (value or "").lower()))
    aliases = {words(c): c for c in cities}
    for city in cities:
        if words(city) == "תל אביב יפו":
            aliases["תל אביב"] = city
    for row in entries:
        store = [row[k] or "" for k in columns.split(",")[3:]]
        inferred = False
        if not store[3] or not re.search("[א-תa-zA-Z]",store[3]):
            label = " " + words(store[1]) + " "
            matches = {city for alias,city in aliases.items() if len(alias) >= 3 and
                       (" " + alias + " ") in label}
            store[3] = matches.pop() if len(matches) == 1 else "ללא עיר מזוהה"
            inferred = store[3] != "ללא עיר מזוהה"
        directory[key(row)] = store + ["", "", inferred]
    if len(directory) < 500:
        raise RuntimeError("Incomplete national branch directory")
    # The newest coverage row can contain a promo file alone. Only attach actual price files.
    seen_dates = set()
    for row in pages("prices_coverage", order="-snapshot_date,chain,store_id",
                     columns="chain,sub_chain_id,store_id,snapshot_date,price_file,price_file_time,price_items"):
        seen_dates.add(row["snapshot_date"])
        if len(seen_dates) > 5:
            break
        store = directory.get(key(row))
        filename = row["price_file"] or ""
        match = re.search(r"PriceFull(\d{13})-", filename, re.I)
        if store and not store[7] and match and (row["price_items"] or 0) > 0:
            store[6:8] = [row["price_file_time"], match[1]]
    write(out / "national-directory.json", {"day": DAY, "stores": directory})
    print("National directory:", len(directory), flush=True)

    return directory


def build(out, *, previous_directory=None, previous_backup=None):
    out.mkdir(exist_ok=True, parents=True)
    observations = []
    if previous_directory is None and (out/'national-directory.json').exists():
        previous_directory = json.loads((out/'national-directory.json').read_bytes())
    try:
        directory = build_directory(out)
        if previous_directory and len(directory) < .95*len(previous_directory['stores']):
            raise ValueError('Large directory coverage drop')
        if previous_directory and previous_directory['day'] > DAY:
            raise ValueError('Directory date would regress')
        directory_state = 'refreshed'
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        row = observation('national', 'over', SOURCE)
        failure(row, 'listing', exc)
        observations.append(row)
        existing = previous_directory
        if existing is None and not (out/'national-directory.json').exists():
            existing = get(PAGES+'national-directory.json')
        if not existing or not existing.get('day') or not existing.get('stores'):
            raise ValueError('No usable prior national directory') from exc
        directory = existing['stores']
        directory_state = 'retained'
        write(out/'national-directory.json', existing)
    try:
        if previous_backup is not None:
            previous = previous_backup
        elif (out/'national-backup.json').exists():
            previous = json.loads((out/'national-backup.json').read_text())
        else:
            previous = get(PAGES+'national-backup.json')
    except SourceError as exc:
        if exc.status != 404: raise
        previous = {}
    backup = defaultdict(dict, {sid: dict(quotes) for sid, quotes in previous.get('stores', {}).items() if sid in directory})
    products = dict(previous.get('products', {}))
    prior_quotes = sum(len(v) for v in backup.values())
    row = observation('national', 'over', SOURCE)
    try:
        for code in CODES:
            for item in pages('prices_market', item_code=code, order='chain,sub_chain_id,store_id',
                              columns='chain,sub_chain_id,store_id,item_code,item_name,item_price,as_of,is_weighted'):
                sid = key(item)
                if str(item['item_code']) != code or sid not in directory or str(item['is_weighted']).lower() not in ('0','false'):
                    continue
                quote = valid_quote(item['item_price'], item['as_of'], 'over')
                if quote:
                    products[code] = item['item_name']
                    accept_quote(backup, sid, code, quote)
        success(row, 'listing')
    except (OSError, ValueError, KeyError) as exc:
        failure(row, 'listing', exc)
    observations.append(row)
    # PriceIL is a separate supplier. Map its private numeric IDs via official
    # chain/store numbers AND an identical nonempty street address.
    by_address = defaultdict(list)
    for sid, store in directory.items():
        if store[7] and text(store[2]) and sid.split("|")[2].isdigit():
            by_address[(store[7], int(sid.split("|")[2]), text(store[2]))].append(sid)
    def priceil(path):
        return get("https://api.priceil.dev" + path)["data"]
    try:
        # Inspect a small fixed public basket; resolve only stores actually returned.
        # At most 3 products + 8 store lookups, under the 12-request run budget.
        row = observation('national', 'priceil', 'https://api.priceil.dev')
        resolved = {}
        for code in CODES[:3]:
            data = priceil('/products/' + code + '/prices')
            product = data.get('product') or {}
            if str(product.get('itemCode')) != code or product.get('isWeighted') is not False:
                continue
            for item in data['prices']:
                quote = valid_quote(item.get('price'), item.get('priceUpdateDate'), 'priceil')
                if not quote or (datetime.fromisoformat(DAY)-datetime.fromisoformat(quote[1])).days > 7:
                    continue
                store_id = item.get('storeId')
                if not isinstance(store_id, int): continue
                if store_id not in resolved:
                    if len(resolved) >= 8: continue
                    store = priceil('/stores/' + str(store_id))
                    matches = by_address.get((str(store.get('chainId')), int(store.get('storeId') or -1), text(store.get('address'))), [])
                    resolved[store_id] = matches[0] if len(matches) == 1 else None
                sid = resolved[store_id]
                if sid:
                    products.setdefault(code, product['itemName'])
                    accept_quote(backup, sid, code, quote)
        success(row, 'listing', resolvedStores=sum(bool(v) for v in resolved.values()))
    except (OSError, ValueError, KeyError) as error:
        failure(row, 'listing', error)
        print("PriceIL temporarily unavailable:", type(error).__name__, flush=True)
    observations.append(row)
    write(out/'national-observations.json', {'schemaVersion':1, 'observations':observations,
          'requestsByDomain':dict(HTTP.budget.requests), 'transferredBytes':HTTP.budget.bytes})
    if not products or not backup:
        raise RuntimeError("Empty national backup")
    changed = any(quotes != previous.get('stores', {}).get(sid) for sid, quotes in backup.items())
    if not changed and prior_quotes and previous.get('day') and backup.keys() == previous['stores'].keys():
        write(out / 'national-backup.json', previous)
    else:
        write(out / 'national-backup.json', {'day': max(DAY, previous.get('day', '')), 'products': products, 'stores': backup})
    return {'directory': directory_state, 'backup': 'updated' if changed else 'retained',
            'observations': observations}


if __name__ == "__main__":
    try:
        build(Path("site"))
    except (OSError, ValueError, RuntimeError) as error:
        print("Retaining previous national publication:", type(error).__name__, flush=True)
        for file in ("national-directory.json", "national-backup.json"):
            previous = get(PAGES + file)
            if not previous.get("day") or not previous.get("stores"):
                raise RuntimeError("Missing previous national publication")
            write(Path("site", file), previous)
