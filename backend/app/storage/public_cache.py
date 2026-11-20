"""Bounded shared cache of public lookup data; never a business-state authority."""
from datetime import datetime, timezone, timedelta
from functools import lru_cache
from hashlib import sha256
import json
import re

import redis


class PublicLookupCache:
    # Only public administrative identity and forecast responses. Routes,
    # addresses, documents, personal preferences and quotes are not admitted.
    TTL = {'/config/district':86400, '/weather/weatherInfo':300}
    PUT = """
        if redis.call('EXISTS',KEYS[1]) == 0 and redis.call('DBSIZE') >= 512 then return 0 end
        redis.call('SET',KEYS[1],ARGV[1],'EX',ARGV[2])
        return 1
    """

    def __init__(self, client, namespace='xingjian'):
        if not re.fullmatch('[a-zA-Z0-9_-]{1,64}', namespace):
            raise ValueError('Invalid Redis namespace')
        self.client, self.prefix = client, namespace+':public:amap:v1:'

    def key(self, path, params, credential):
        digest=sha256(json.dumps([path,params,sha256(credential.encode()).hexdigest()],sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        return self.prefix+digest

    def get(self, path, params, credential):
        if path not in self.TTL:return None
        try:
            value=self.client.get(self.key(path,params,credential))
            if value is None or len(value)>65536:return None
            entry=json.loads(value)
            if (not isinstance(entry,dict) or not isinstance(entry.get('data'),dict)
                    or datetime.fromisoformat(entry['expires_at'])<=datetime.now(timezone.utc)):
                return None
            fetched=datetime.fromisoformat(entry['fetched_at'])
            expires=datetime.fromisoformat(entry['expires_at'])
            if fetched.tzinfo is None or not 0<(expires-fetched).total_seconds()<=self.TTL[path]:return None
            if not self.valid(path,entry['data']):return None
            return entry
        except (redis.RedisError,ValueError,TypeError,KeyError):
            return None  # Cache failure always falls back to the actual source.

    @staticmethod
    def valid(path, data):
        field='districts' if path=='/config/district' else 'forecasts'
        return str(data.get('status'))=='1' and isinstance(data.get(field),list) and bool(data[field])

    def put(self, path, params, credential, data):
        if path not in self.TTL or not self.valid(path,data):return None
        now=datetime.now(timezone.utc)
        entry={'data':data,'fetched_at':now.isoformat(),'expires_at':(now+timedelta(seconds=self.TTL[path])).isoformat()}
        encoded=json.dumps(entry,ensure_ascii=False,separators=(',',':'))
        if len(encoded.encode())>65536:return None
        try:
            self.client.eval(self.PUT,1,self.key(path,params,credential),encoded,self.TTL[path])
        except redis.RedisError:
            pass
        return entry


@lru_cache(maxsize=8)
def _cache(url, namespace):
    client=redis.Redis.from_url(url,socket_connect_timeout=.2,socket_timeout=.2,
                               decode_responses=True,max_connections=8,
                               retry=redis.retry.Retry(redis.backoff.NoBackoff(),0))
    return PublicLookupCache(client,namespace)


def public_cache(settings):
    url=settings.redis_url.get_secret_value()
    return _cache(url,settings.redis_namespace) if url and not settings.offline_demo else None
