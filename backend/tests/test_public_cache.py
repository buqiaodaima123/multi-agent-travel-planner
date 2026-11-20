"""Public lookup isolation/freshness, including optional real Redis integration."""
import json,os,time
from datetime import date,datetime,timezone,timedelta
from uuid import uuid4
import httpx
import pytest
import redis
from app.storage.public_cache import PublicLookupCache
from app.tools.amap import AmapClient
from app.tools.rail_locations import RailLocationResolver
from app.config import Settings
from app.errors import ToolError


@pytest.fixture
def cache():
    url=os.environ.get('TRAVEL_TEST_REDIS_URL')
    if not url:pytest.skip('TRAVEL_TEST_REDIS_URL required for native Redis cache tests')
    client=redis.Redis.from_url(url,decode_responses=True,socket_timeout=1,socket_connect_timeout=1)
    cache=PublicLookupCache(client,'test_'+uuid4().hex)
    try:yield cache
    finally:
        keys=list(client.scan_iter(match=cache.prefix+'*'))
        if keys:client.delete(*keys)
        client.close()


@pytest.fixture
def source(monkeypatch):
    calls=[];response={'status':'1','forecasts':[{'casts':[{'date':str(date.today()),'dayweather':'晴','daytemp':'22','nighttemp':'12'}]}]}
    def handle(request):
        calls.append(request)
        return httpx.Response(200,json=response)
    original=httpx.Client
    monkeypatch.setattr('app.tools.amap.httpx.Client',lambda **kw:original(transport=httpx.MockTransport(handle),**kw))
    return calls,response


def test_two_clients_share_weather_without_resetting_source_time(cache,source):
    calls,_=source
    a=AmapClient('test-provider',public_cache=cache)
    b=AmapClient('test-provider',public_cache=PublicLookupCache(cache.client,cache.prefix.split(':')[0]))
    first=a.weather('杭州',[date.today()])
    key=cache.key('/weather/weatherInfo',{'city':'杭州','extensions':'all'},'test-provider')
    ttl=cache.client.pttl(key)
    second=b.weather('杭州',[date.today()])
    assert len(calls)==1 and first==second and b.last_cache_info['hit']
    assert a.last_cache_info['fetched_at']==b.last_cache_info['fetched_at']
    assert 0<cache.client.pttl(key)<=ttl


def test_admin_identity_preserves_source_time_and_separates_provider_accounts(cache,source):
    calls,response=source
    response.clear();response.update(status='1',districts=[{'name':'吉林市','adcode':'220200','level':'city'}])
    a=AmapClient('provider-a',public_cache=cache);b=AmapClient('provider-a',public_cache=cache)
    req=Settings(_env_file=None)
    one=RailLocationResolver(req,client=a,cache={}).resolve('吉林市')
    two=RailLocationResolver(req,client=b,cache={}).resolve('吉林市')
    assert one==two and one[0]=='吉林' and len(calls)==1
    AmapClient('provider-b',public_cache=cache)._request('/config/district',{'keywords':'吉林市','subdistrict':'0','extensions':'base'})
    assert len(calls)==2
    assert all('吉林市' not in key and 'provider' not in key for key in cache.client.scan_iter(match=cache.prefix+'*'))


def test_private_addresses_and_routes_are_not_cached(cache,source):
    calls,response=source
    response.clear();response.update(status='1',geocodes=[])
    client=AmapClient('provider',public_cache=cache)
    for _ in range(2):client._request('/geocode/geo',{'address':'用户私人地址','city':'杭州'})
    assert len(calls)==2 and not list(cache.client.scan_iter(match=cache.prefix+'*'))


def test_expired_or_malformed_cache_never_becomes_fresh_data(cache,source):
    calls,_=source
    params={'city':'杭州','extensions':'all'}
    key=cache.key('/weather/weatherInfo',params,'provider')
    cache.client.set(key,json.dumps({'data':{'status':'1','forecasts':[{}]},'fetched_at':datetime.now(timezone.utc).isoformat(),
                                   'expires_at':(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()}),ex=60)
    AmapClient('provider',public_cache=cache).weather('杭州',[date.today()])
    assert len(calls)==1
    cache.client.pexpire(key,1);time.sleep(.02)
    assert cache.get('/weather/weatherInfo',params,'provider') is None


def test_cache_outage_falls_back_to_actual_source(source):
    class Broken:
        def get(self,*a):raise redis.ConnectionError('private-password')
        def eval(self,*a):raise redis.ConnectionError('private-password')
    client=AmapClient('provider',public_cache=PublicLookupCache(Broken()))
    assert client.weather('杭州',[date.today()])[0].condition=='晴'
    assert len(source[0])==1


def test_configured_cache_outage_does_not_add_retry_backoff(source):
    from app.storage.public_cache import public_cache
    cache=public_cache(Settings(_env_file=None,offline_demo=False,redis_url='redis://127.0.0.1:1/2',redis_namespace='test_'+uuid4().hex))
    started=time.monotonic()
    try:
        client=AmapClient('provider',public_cache=cache)
        assert client.weather('杭州',[date.today()])[0].condition=='晴'
        assert time.monotonic()-started<2
        assert len(source[0])==1
    finally:cache.client.close()


def test_failed_source_response_is_not_cached(cache,source):
    calls,response=source
    response.clear();response.update(status='0',info='failed',infocode='10001')
    client=AmapClient('provider',public_cache=cache)
    for _ in range(2):
        with pytest.raises(ToolError):client.weather('杭州',[date.today()])
    assert len(calls)==2 and not list(cache.client.scan_iter(match=cache.prefix+'*'))
