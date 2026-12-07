import json
from datetime import datetime, timedelta
import xml.etree.ElementTree as ET

import pytest

import build_feed as feed
import import_prices as prices
from collector_http import SourceError
from test_collection import xml

PAGES = feed.BASE


def read(path):
    return json.loads(path.read_bytes())


def initial():
    now = datetime.now(prices.TZ)
    verified = (now-timedelta(days=1)).isoformat()
    stores = [
        {'id': 100001, 'parent': 'שופרסל', 'name': 'Fixture One', 'subChainId': 1,
         'checkedAt': now.isoformat(), 'verifiedAt': verified, 'file': 'older'},
        {'id': 200001, 'parent': 'קרפור', 'name': 'Fixture Two', 'subChainId': 1,
         'checkedAt': now.isoformat(), 'verifiedAt': verified, 'file': 'older'},
    ]
    catalog = {'stores': stores, 'rows': [ ['7290004131074', 'Fixture milk', 1, 'liter', '',
                [[store['id'], 700, verified[:10]] for store in stores]] ], 'weights': []}
    data = json.dumps(catalog).encode()
    digest = feed.checksum(data)
    key = 'test:retail|1|1'
    directory = {'day': verified[:10], 'stores': {key: ['Retailer', 'Store']}}
    backup = {'day': verified[:10], 'products': {'1': 'Milk'}, 'stores': {key: {'1': [700, verified[:10], 'over']}}}
    files = {PAGES+'latest.json': json.dumps({'sha256': digest}).encode(),
             PAGES+'catalog-'+digest+'.json': data,
             PAGES+'national-directory.json': json.dumps(directory).encode(),
             PAGES+'national-backup.json': json.dumps(backup).encode()}
    return files, digest


def reader(files):
    def remote(url, *, optional=False):
        return files.get(url) if optional else files[url]
    return remote


def simulate(monkeypatch, *, reason='server_error', recover=False):
    calls = []
    def directory(chain):
        calls.append(chain)
        if chain==prices.CARREFOUR and not (recover and calls.count(chain)>1):
            raise SourceError(reason, 'fixture Carrefour list')
        root = ET.fromstring(f'''<Root><ChainID>{chain}</ChainID><SubChains><SubChain>
          <SubChainID>1</SubChainID><Stores><Store><StoreID>1</StoreID><StoreName>Fixture</StoreName>
          <City>7100</City></Store></Stores></SubChain></SubChains></Root>''')
        filename = 'PriceFull'+chain+'-001-'+datetime.now(prices.TZ).strftime('%Y%m%d-000000')+'.gz'
        return root, lambda _: (filename, lambda: xml(chain))
    monkeypatch.setattr(prices, 'shufersal_directory', lambda: directory(prices.CHAIN))
    monkeypatch.setattr(prices, 'carrefour_directory', lambda: directory(prices.CARREFOUR))
    def bad_archive(*_, **__):
        raise SourceError('archive_validator', 'fixture corrupt archive')
    monkeypatch.setattr(prices, 'archived_files', bad_archive)
    return calls


def national_outage(*_, **__):
    raise SourceError('rate_limited', 'fixture Over outage')


def test_partial_release_preserves_catalog_and_reports_unknown_fetch(tmp_path, monkeypatch):
    calls = simulate(monkeypatch)
    files, old_digest = initial()
    site = tmp_path/'site'
    result = feed.build(site, run_id='first', slot='2026120709:17', read=reader(files),
                        national=national_outage, wait=lambda _: None)
    health = read(site/'health.json')
    assert result['status'] == health['status'] == 'degraded'
    assert calls.count(prices.CHAIN) == 1 and calls.count(prices.CARREFOUR) == 2
    assert len(result['attempts']) == 2 and result['attempts'][1]['sources'] == [prices.CARREFOUR]
    assert health['stores']['100001']['retained'] is False
    assert health['stores']['100001']['fetched_at']
    assert health['stores']['200001']['retained'] is True
    assert health['stores']['200001']['fetched_at'] is None
    assert result['collectors']['national']['status'] == 'degraded'
    assert (site/f'catalog-{old_digest}.json').read_bytes() == files[PAGES+f'catalog-{old_digest}.json']
    latest = read(site/'latest.json')['sha256']
    assert feed.checksum((site/f'catalog-{latest}.json').read_bytes()) == latest
    assert read(site/'national-backup.json') == json.loads(files[PAGES+'national-backup.json'])
    served = {PAGES+p.name: p.read_bytes() for p in site.iterdir()}
    assert feed.build(tmp_path/'duplicate', run_id='first', read=reader(served))['status'] == 'duplicate'
    assert feed.build(tmp_path/'late', run_id='late-native-run', slot='2026120709:17',
                      read=reader(served))['status'] == 'duplicate'
    targeted = feed.build(tmp_path/'target', run_id='retry', only={prices.CARREFOUR}, read=reader(served), wait=lambda _: None)
    assert targeted['last_full_started_at'] == result['last_full_started_at']
    assert targeted['collectors'][prices.CHAIN]['status'] == 'skipped'
    assert read(tmp_path/'target'/'health.json')['stores']['100001']['fetched_at'] == health['stores']['100001']['fetched_at']


def test_failed_publication_leaves_no_candidate(tmp_path, monkeypatch):
    calls = simulate(monkeypatch, reason='rate_limited')
    files, _ = initial()
    del files[PAGES+'national-backup.json']
    with pytest.raises(ValueError, match='No usable previous'):
        feed.build(tmp_path/'bad', run_id='bad', read=reader(files), national=national_outage,
                   wait=lambda _: None)
    assert not (tmp_path/'bad').exists()
    assert calls.count(prices.CARREFOUR) == 1


def test_release_change_at_preflight_refuses_assembled_candidate(tmp_path, monkeypatch):
    simulate(monkeypatch, recover=True)
    files, _ = initial()
    seen = 0
    def read_moving(url, *, optional=False):
        nonlocal seen
        if url == PAGES+'publication.json':
            seen += 1
            if seen == 2:
                return b'{"schema":1,"run_id":"other"}'
        return reader(files)(url, optional=optional)
    with pytest.raises(ValueError, match='Publication changed'):
        feed.build(tmp_path/'bad', run_id='bad', read=read_moving, national=national_outage,
                   wait=lambda _: None)
    assert not (tmp_path/'bad').exists()
