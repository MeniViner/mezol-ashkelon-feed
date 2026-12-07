"""Targeted, bounded Carrefour recovery through the public Over archive."""
from pathlib import PurePosixPath
from collector_http import SafeClient, Budget
from collector_archive import RangeReader, open_archive, read_member, ARCHIVE_HOST

API = 'https://www.over.org.il/api/'
DATASET = '2e0a7e7b-2bbb-4bbe-8e13-d87c90bca124'


def archived_files(client=None):
    client = client or SafeClient({'www.over.org.il', ARCHIVE_HOST}, Budget(requests=100, bytes_limit=15_000_000))
    version = client.get(API + 'v1/datasets/' + DATASET + '/versions/latest').raise_for_status().json()
    handles, archives = {}, []
    try:
        parts = [r for r in version['resources'] if r['name'] == '_zip_parts']
        if len(parts) > 4: raise ValueError('Archive part budget exceeded')
        for resource in parts:
            archive = open_archive(client, resource['download_url'])
            archives.append(archive)
            for info in archive.infolist():
                name = PurePosixPath(info.filename).name
                if name.startswith(('PriceFull7290055700007-', 'Stores7290055700007-')):
                    if name in handles: raise ValueError('Ambiguous duplicate archive filename')
                    handles[name] = (archive, info)
    except Exception:
        for archive in archives: archive.close()
        raise
    def read(name):
        archive, entry = handles[name]
        return read_member(archive, entry)
    read.close = lambda: [a.close() for a in archives]
    read.source_url = API + 'v1/datasets/' + DATASET + '/versions/' + str(version['version_number'])
    return list(handles), read
