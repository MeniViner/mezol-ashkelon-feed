"""Assemble an Ashkelon Pages candidate and operational health report."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import gzip
from collector_payload import bounded_gzip
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4

import import_prices
import national_feed
from collector_http import Budget, SafeClient
from run_slots import resolve

BASE = 'https://meniviner.github.io/mezol-ashkelon-feed/'
BUNDLED = 'https://me-zol.web.app/ashkelon.json'
ARCHIVE = 'pub-63c02556dabd4956af9500eb8fe7198c.r2.dev'
CHAINS = {import_prices.CHAIN, import_prices.CARREFOUR}
TRANSIENT = {'server_error', 'transport', 'TimeoutError', 'ConnectionResetError'}
BLOCKED = {'rate_limited', 'access_denied', 'circuit_open', 'request_budget', 'byte_budget', 'deadline'}
ANCILLARY = ('national-directory.json', 'national-backup.json')


def checksum(body):
    return hashlib.sha256(body).hexdigest()


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else None
    except (TypeError, ValueError):
        return None


def write(path, doc):
    tmp = path.with_name(path.name+'.tmp')
    tmp.write_text(json.dumps(doc, ensure_ascii=False, allow_nan=False, separators=(',', ':'), sort_keys=True))
    tmp.replace(path)


def previous_data(read):
    body = read(BASE+'latest.json', optional=True)
    if body is None:
        return read(BUNDLED), None, None
    manifest = json.loads(body)
    digest = manifest['sha256']
    if not re.fullmatch(r'[a-f0-9]{64}', digest):
        raise ValueError('Invalid previous catalog revision')
    data = read(f'{BASE}catalog-{digest}.json')
    if checksum(data) != digest:
        raise ValueError('Previous catalog checksum mismatch')
    return data, manifest, body


def validate_catalog(data, previous):
    catalog = json.loads(data)
    stores = {row['id']: row for row in catalog['stores']}
    if len(stores) != len(catalog['stores']):
        raise ValueError('Duplicate Ashkelon store id')
    packages = Counter()
    for row in catalog['rows']:
        for sid, price, *_ in row[-1]:
            if sid not in stores or type(price) is not int or price <= 0:
                raise ValueError('Invalid Ashkelon quote')
            packages[sid] += 1
    for row in catalog.get('weights', []):
        for sid, price, *_ in row[-1]:
            if sid not in stores or type(price) is not int or price <= 0:
                raise ValueError('Invalid Ashkelon weight quote')
    usable = {sid: row for sid, row in stores.items() if row.get('verifiedAt') and packages[sid]}
    if {row['parent'] for row in usable.values()} != {'שופרסל', 'קרפור'}:
        raise ValueError('No usable Ashkelon catalog for both retailers')
    for sid, old in previous.items():
        if not old.get('verifiedAt'):
            continue
        row = usable.get(sid)
        old_time = timestamp(old['verifiedAt'])
        new_time = timestamp((row or {}).get('verifiedAt'))
        if (not row or row['parent'] != old['parent']
                or old.get('subChainId') is not None and row.get('subChainId') != old['subChainId']
                or old_time is not None and (new_time is None or new_time < old_time)):
            raise ValueError('Previously verified Ashkelon branch lost or regressed')
    return stores


def codes(rows):
    return sorted({stage['code'] for row in rows for stage in row['stages'].values()
                   if stage.get('status') == 'failed'})


def refresh_catalog(path, only, wait, collect):
    report_path = path.with_suffix('.observations.json')
    started = monotonic()
    problems = collect(path, only=only)
    rows = json.loads(report_path.read_bytes())['observations']
    per_chain = {chain: set(codes(row for row in rows if row['chain'] == chain)) for chain in CHAINS}
    transient = {chain for chain, errors in per_chain.items() if errors & TRANSIENT and not errors & BLOCKED}
    attempts = [{'seconds': round(monotonic()-started, 3), 'sources': sorted(only or CHAINS), 'errors': codes(rows)}]
    if transient and only is None:
        wait(2)
        started = monotonic()
        saved = path.read_bytes()
        try:
            retry_problems = collect(path, only=transient)
        except (OSError, ValueError, RuntimeError):
            path.write_bytes(saved)
            attempts.append({'seconds': round(monotonic()-started, 3), 'sources': sorted(transient),
                             'errors': ['retry_interrupted']})
        else:
            retried = json.loads(report_path.read_bytes())['observations']
            attempts.append({'seconds': round(monotonic()-started, 3), 'sources': sorted(transient),
                             'errors': codes(retried)})
            problems += retry_problems
            rows += retried
    return problems, rows, attempts


def classify(stores, previous, observations, previous_health, now):
    success = {}
    for row in observations:
        fetched, completed = timestamp(row.get('fetchedAt')), timestamp(row.get('completedAt'))
        store = stores.get(row.get('storeId'), {})
        stage = row['stages']
        if (row.get('decision') == 'accepted' and fetched and completed and fetched <= completed <= now
                and row.get('rawSha256') == store.get('rawSha256') and row.get('rawSha256')
                and row.get('file') == store.get('file') and row['source'] == store.get('retrievedFrom')
                and stage['identity'].get('gln') == row['chain']
                and stage['identity'].get('storeId', -1000000) + (100000 if row['chain'] == import_prices.CHAIN else 200000) == row.get('storeId')
                and all(stage[k]['status'] == 'ok' for k in ('download','decompression','parsing','identity'))):
            success[row['storeId']] = row['fetchedAt']
    health = {}
    for sid, store in stores.items():
        source = timestamp(store.get('verifiedAt'))
        age = (now-source).total_seconds()/3600 if source else None
        old = previous.get(sid, {})
        retains = bool(source and old.get('verifiedAt') == store.get('verifiedAt')
                       and old.get('file') == store.get('file') and old.get('subChainId') == store.get('subChainId')
                       and old.get('rawSha256') == store.get('rawSha256') and sid not in success)
        history = previous_health.get('stores', {}).get(str(sid), {})
        prior_fetch = timestamp(history.get('fetched_at'))
        fetched = success.get(sid)
        if not fetched and retains and prior_fetch and prior_fetch <= now:
            fetched = history['fetched_at']
        freshness = ('unknown' if age is None else 'future' if age < -.25 else
                     'fresh' if age <= 24 else 'aging' if age <= 48 else 'stale')
        health[str(sid)] = {
            'status': freshness,
            'availability': 'verified' if source else 'missing',
            'source_timestamp': store.get('verifiedAt') if source else None, 'fetched_at': fetched,
            'retained': False if sid in success else True if retains else None,
            'provenance': {'retailer': 'retailer', 'over.org.il': 'archive'}.get(store.get('retrievedFrom'), 'unknown'),
        }
    return health


def public_reader():
    client = SafeClient({'meniviner.github.io', 'me-zol.web.app'},
                        Budget(requests=18, bytes_limit=120_000_000, interval=.12),
                        max_bytes=50_000_000)

    def read(url, *, optional=False):
        result = client.get(url, params={'capture':uuid4().hex}, headers={'Cache-Control': 'no-cache'})
        if optional and result.status_code == 404:
            return None
        return result.raise_for_status().content

    return read


def build(output=Path('site'), *, run_id=None, only=None, slot=None, read=None, collect=import_prices.publish,
          national=national_feed.build, wait=sleep, report=None):
    started = monotonic()
    started_at = datetime.now(timezone.utc).isoformat()
    run_id = run_id or os.environ.get('GITHUB_RUN_ID') or datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')
    read = read or public_reader()
    previous_marker = read(BASE+'publication.json', optional=True)
    marker = json.loads(previous_marker) if previous_marker else {}
    if marker and marker.get('schema') != 1:
        raise ValueError('Invalid previous publication')
    if marker.get('run_id') == run_id:
        return {'status': 'duplicate', 'run_id': run_id, 'revision': marker['revision']}
    prior_data, prior_manifest, prior_pointer = previous_data(read)
    if marker and (not prior_manifest or marker['revision'] != prior_manifest['sha256']
                   or checksum(prior_pointer) != marker['files']['latest.json']):
        raise ValueError('Current Ashkelon catalog and health are from different releases')
    previous = {row['id']: row for row in json.loads(prior_data)['stores']}

    prior_ancillary = {}
    for name in ANCILLARY:
        body = read(BASE+name, optional=True)
        if marker and (body is None or checksum(body) != marker['files'][name]):
            raise ValueError('Previous national file checksum mismatch')
        prior_ancillary[name] = json.loads(body) if body else None
    prior_health, prior_ops = {}, {}
    if marker:
        raw = read(BASE+'health.json')
        if checksum(raw) != marker['health_sha256']:
            raise ValueError('Previous health checksum mismatch')
        prior_health = json.loads(raw)
        raw = read(BASE+'operations.json')
        if checksum(raw) != marker['operations_sha256']:
            raise ValueError('Previous operations checksum mismatch')
        prior_ops = json.loads(raw)
        if slot and slot in prior_ops.get('covered_slots', []):
            return {'status': 'duplicate', 'run_id': run_id, 'revision': marker['revision'], 'slot': slot}

    # All collectors in this runner share request pacing and open circuits.
    shared = Budget(requests=300, per_domain=150, bytes_limit=65_000_000,
                    domain_limits={'over.org.il': 60, ARCHIVE: 60, 'api.priceil.dev': 12},
                    domain_intervals={'over.org.il': 2.2, ARCHIVE: 2.2}, deadline=monotonic()+22*60)
    price_client, national_client = import_prices.HTTP, national_feed.HTTP
    import_prices.HTTP = SafeClient(price_client.hosts, Budget(requests=140, interval=0, parent=shared))
    national_feed.HTTP = SafeClient(national_client.hosts, Budget(requests=160, interval=0, parent=shared))
    try:
        with TemporaryDirectory(prefix='mezol-ashkelon-', dir=output.parent) as temp:
            root = Path(temp)/'candidate'
            root.mkdir()
            bundle = Path(temp)/'catalog.gz'
            bundle.write_bytes(gzip.compress(prior_data, mtime=0))
            collection_start = monotonic()
            problems, observations, attempts = refresh_catalog(bundle, only, wait, collect)
            collection_seconds = monotonic()-collection_start
            data = bounded_gzip(bundle.read_bytes())
            stores = validate_catalog(data, previous)
            national_start = monotonic()
            if only is None:
                try:
                    ancillary = national(root, previous_directory=prior_ancillary[ANCILLARY[0]],
                                         previous_backup=prior_ancillary[ANCILLARY[1]])
                except (OSError, ValueError, KeyError, RuntimeError) as exc:
                    ancillary = {'directory': 'retained', 'backup': 'retained', 'observations': [],
                                 'error': getattr(exc, 'code', type(exc).__name__)}
                    for name, old in prior_ancillary.items():
                        if not old or not old.get('day') or not old.get('stores'):
                            raise ValueError('No usable previous national assets') from exc
                        write(root/name, old)
            else:
                ancillary = {'directory': 'skipped', 'backup': 'skipped', 'observations': []}
                for name, old in prior_ancillary.items():
                    if not old or not old.get('day') or not old.get('stores'):
                        raise ValueError('A targeted retry requires existing national assets')
                    write(root/name, old)
            for name in ANCILLARY:
                published = json.loads((root/name).read_bytes())
                if not published.get('day') or not published.get('stores'):
                    raise ValueError('Invalid national asset in Ashkelon candidate')
            (root/'national-observations.json').unlink(missing_ok=True)
            completed = datetime.now(timezone.utc)
            health_stores = classify(stores, previous, observations, prior_health, completed)
            collectors = {}
            for chain in sorted(CHAINS):
                errors = codes(row for row in observations if row['chain'] == chain)
                collectors[chain] = {'status': 'skipped' if only and chain not in only else
                                     'degraded' if errors else 'healthy', 'errors': errors}
            national_errors = codes(ancillary.pop('observations'))
            if ancillary.get('error'):
                national_errors.append(ancillary['error'])
            collectors['national'] = {'status': 'skipped' if only else
                                      'degraded' if national_errors or ancillary['directory']=='retained' else 'healthy',
                                      'errors': national_errors}
            degraded = (only or problems or any(x['status'] != 'healthy' for x in collectors.values())
                        or any(x['availability'] != 'verified' or x['status'] != 'fresh' or x['provenance'] != 'retailer'
                               for x in health_stores.values()))
            status = 'degraded' if degraded else 'healthy'
            health = {'schema_version': '1.0.0', 'generated_at': completed.isoformat(), 'status': status,
                      'stores': health_stores}
            ops = {'schema': 1, 'run_id': run_id, 'status': status, 'collectors': collectors,
                   'mode': 'targeted' if only else 'full', 'attempts': attempts, 'national': ancillary,
                   'last_full_started_at': prior_ops.get('last_full_started_at') if only else started_at,
                   'covered_slots': sorted(set(prior_ops.get('covered_slots', [])) | ({slot} if slot else set()))[-16:],
                   'collection_seconds': round(collection_seconds, 3),
                   'national_seconds': round(monotonic()-national_start, 3),
                   'requests_by_domain': dict(shared.requests), 'transferred_bytes': shared.bytes,
                   'seconds': round(monotonic()-started, 3)}
            if report:
                report(ops)
            digest = checksum(data)
            (root/f'catalog-{digest}.json').write_bytes(data)
            if prior_manifest and prior_manifest['sha256'] != digest:
                (root/f"catalog-{prior_manifest['sha256']}.json").write_bytes(prior_data)
            latest = {'sha256': digest, 'checkedAt': max(store['checkedAt'] for store in stores.values())}
            write(root/'latest.json', latest)
            write(root/'health.json', health)
            write(root/'operations.json', ops)
            files = {name: checksum((root/name).read_bytes()) for name in (*ANCILLARY, 'latest.json')}
            write(root/'publication.json', {'schema': 1, 'run_id': run_id, 'revision': digest, 'files': files,
                                            'health_sha256': checksum((root/'health.json').read_bytes()),
                                            'operations_sha256': checksum((root/'operations.json').read_bytes())})
            if read(BASE+'publication.json', optional=True) != previous_marker:
                raise ValueError('Publication changed during collection')
            if not marker:
                active = read(BASE+'latest.json', optional=True)
                if (json.loads(active) if active else None) != prior_manifest:
                    raise ValueError('Legacy catalog changed during collection')
                for name, old in prior_ancillary.items():
                    newest = read(BASE+name, optional=True)
                    if (json.loads(newest) if newest else None) != old:
                        raise ValueError('Legacy national assets changed during collection')
            root.replace(output)
            return {**ops, 'revision': digest, 'site_bytes': sum(p.stat().st_size for p in output.iterdir())}
    finally:
        import_prices.HTTP, national_feed.HTTP = price_client, national_client


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--output', type=Path, default=Path('site'))
    parser.add_argument('--report', type=Path, default=Path('operations.json'))
    parser.add_argument('--only', help='Comma-separated retailer GLNs for targeted recovery')
    parser.add_argument('--slot', help='Explicit scheduled slot YYYYMMDDHH:MM for watchdog recovery')
    parser.add_argument('--schedule', help='Original scheduled slot HH:MM in Asia/Jerusalem')
    args = parser.parse_args()
    only = set(args.only.split(',')) if args.only else None
    if args.output.exists() or only is not None and only - CHAINS or not re.fullmatch(r'[a-zA-Z0-9_.-]{1,100}', args.run_id):
        parser.error('Invalid run id, retailer selection or existing output path')
    try:
        slot = resolve(args.schedule, args.slot, {'09:17'}, datetime.now(timezone.utc))
        if slot and only:
            raise ValueError('A targeted retry cannot cover a scheduled slot')
    except ValueError as exc:
        parser.error(str(exc))
    started = monotonic()
    report = {}
    def save(metrics):
        report.update(metrics)
        write(args.report, report)
    try:
        save(build(args.output, run_id=args.run_id, only=only, slot=slot, report=save))
    except Exception as exc:
        save({'schema': 1, 'run_id': args.run_id, 'status': 'failed',
              'error': getattr(exc, 'code', type(exc).__name__), 'seconds': round(monotonic()-started, 3)})
        raise


if __name__ == '__main__':
    main()
