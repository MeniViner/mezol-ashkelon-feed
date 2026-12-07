import gzip
import json
from collections import defaultdict
from datetime import datetime, timedelta
from unittest.mock import Mock
import xml.etree.ElementTree as ET

import pytest
import import_prices as prices
import national_feed as national
from collector_http import SourceError
from collector_contract import observation


def xml(chain=prices.CHAIN, sub=1, store=1):
    return f'''<Root><ChainID>{chain}</ChainID><SubChainID>{sub}</SubChainID><StoreID>{store}</StoreID>
    <Items><Item><ItemCode>7290004131074</ItemCode><ItemType>1</ItemType><ItemName>Fixture milk</ItemName>
    <bIsWeighted>0</bIsWeighted><Quantity>1</Quantity><UnitQty>ליטר</UnitQty><ItemPrice>5.90</ItemPrice>
    <PriceUpdateTime>2026-12-07</PriceUpdateTime></Item></Items></Root>'''.encode()


def test_price_observations_and_decimal_contract():
    row=observation(prices.CHAIN,'retailer')
    items,weights=prices.price_rows(prices.CHAIN,1,lambda:gzip.compress(xml()),1,observed=row)
    assert items['7290004131074'][4]==590 and not weights
    assert row['stages']['identity']['status']=='ok'
    assert len(row['rawSha256'])==64


@pytest.mark.parametrize('chain,sub,store', [(prices.CARREFOUR,1,1),(prices.CHAIN,2,1),(prices.CHAIN,1,2)])
def test_wrong_identity_never_used(chain,sub,store):
    with pytest.raises(prices.IdentityMismatch): prices.price_rows(prices.CHAIN,1,lambda:xml(chain,sub,store),1)


def test_only_explicit_binding_allows_alternate_number():
    result=prices.price_rows(prices.CARREFOUR,101,lambda:xml(prices.CARREFOUR,1,123),1,{'xmlStore':123})
    assert result[0]
    with pytest.raises(prices.IdentityMismatch): prices.price_rows(prices.CARREFOUR,101,lambda:xml(prices.CARREFOUR,1,123),1)


def test_carrefour_binding_collision_remains_unresolved():
    root=ET.fromstring(f'''<Root><ChainID>{prices.CARREFOUR}</ChainID><SubChains><SubChain><SubChainID>1</SubChainID><Stores>
    <Store><StoreID>101</StoreID><StoreName>A (1234)</StoreName><City>7100</City></Store>
    <Store><StoreID>123</StoreID><StoreName>B</StoreName><City>7100</City></Store>
    </Stores></SubChain></SubChains></Root>''')
    assert 'identityBinding' not in prices.branch_directory(prices.CARREFOUR,root)[101]


@pytest.mark.parametrize('amount,stamp', [('NaN','2026-12-07'),('0','2026-12-07'),('2','wrong'),('5','2999-01-01')])
def test_invalid_quotes_rejected(amount,stamp):
    assert national.valid_quote(amount,stamp,'priceil') is None


def test_fallback_cannot_replace_newer_or_equal_preferred_price():
    b=defaultdict(dict,{'store':{'code':[700,'2026-12-07','over']}})
    national.accept_quote(b,'store','code',[100,'2026-12-06','priceil'])
    national.accept_quote(b,'store','code',[200,'2026-12-07','priceil'])
    assert b['store']['code']==[700,'2026-12-07','over']
    b['store']['code']=[800,'2026-12-07','priceil']
    national.accept_quote(b,'store','code',[200,'2026-12-07','over'])
    assert b['store']['code']==[800,'2026-12-07','priceil']


def test_priceil_runs_when_over_is_down_and_preserves_last_good(tmp_path,monkeypatch):
    sid='chain|1|1'; code=national.CODES[0]
    directory={'day':'2026-12-01','stores':{sid:['chain','store','street 1','city','','',national.DAY,'7290000000001',False]}}
    (tmp_path/'national-directory.json').write_text(json.dumps(directory))
    previous={'day':'2026-12-01','products':{code:'Milk'},'stores':{sid:{code:[700,'2026-12-01','over']}}}
    (tmp_path/'national-backup.json').write_text(json.dumps(previous))
    def unavailable(*args,**kwargs): raise SourceError('server_error','over')
    monkeypatch.setattr(national,'build_directory',unavailable)
    monkeypatch.setattr(national,'pages',unavailable)
    calls=[]
    def get(url):
        calls.append(url)
        if '/stores/' in url:
            return {'data':{'chainId':'7290000000001','storeId':'1','address':'street 1'}}
        product_code=url.split('/products/')[1].split('/')[0]
        return {'data':{'product':{'itemCode':product_code,'isWeighted':False,'itemName':'Milk'},
                        'prices':[{'storeId':7,'price':'5.90','priceUpdateDate':national.DAY}]}}
    monkeypatch.setattr(national,'get',get)
    national.build(tmp_path)
    result=json.loads((tmp_path/'national-backup.json').read_text())
    assert result['stores'][sid][code]==[590,national.DAY,'priceil']
    assert len(calls)==4
    assert json.loads((tmp_path/'national-directory.json').read_text())==directory


def test_direct_carrefour_first_even_in_actions(tmp_path,monkeypatch):
    monkeypatch.setenv('GITHUB_ACTIONS','true')
    calls=[]
    def fail_directory():
        calls.append('direct')
        raise ValueError('fixture outage')
    def fail_archive(*args):
        calls.append('archive')
        raise ValueError('fixture outage')
    monkeypatch.setattr(prices,'shufersal_directory',fail_directory)
    monkeypatch.setattr(prices,'carrefour_directory',fail_directory)
    monkeypatch.setattr(prices,'archived_files',fail_archive)
    with pytest.raises(ValueError,match='baseline'): prices.publish(tmp_path/'catalog.gz')
    assert calls==['direct','direct','archive']


def test_dtd_input_rejected_before_xml_parser():
    with pytest.raises(ValueError,match='DTD'): prices.price_rows(prices.CHAIN,1,lambda:b'<!DOCTYPE Root><Root/>')
