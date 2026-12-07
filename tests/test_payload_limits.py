import gzip
from functools import partial

import pytest

from collector_payload import bounded_gzip
import import_prices


def test_concatenated_gzip_cannot_bypass_expansion_ceiling():
    data = gzip.compress(b'a' * 60) + gzip.compress(b'b' * 60)
    with pytest.raises(ValueError, match='Expanded'):
        bounded_gzip(data, limit=100)
    assert bounded_gzip(data, limit=120) == b'a' * 60 + b'b' * 60


def test_oversize_prior_catalog_is_refused_before_collection(tmp_path, monkeypatch):
    target = tmp_path / 'catalog.gz'
    body = gzip.compress(b' ' * 101)
    target.write_bytes(body)
    monkeypatch.setattr(import_prices, 'bounded_gzip', partial(bounded_gzip, limit=100))
    with pytest.raises(ValueError, match='Expanded'):
        import_prices.publish(target)
    assert target.read_bytes() == body
