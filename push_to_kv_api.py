# -*- coding: utf-8 -*-
"""用 API 令牌把已抓好的数据写入 KV（CI 环境路径，不依赖浏览器会话）"""
import json, sys, urllib.request, urllib.error

TOK = sys.argv[1]
ACC = 'a8be8af0c3adf60e25b8fe97afaa1bc4'
NS = '26d878f924654895a3ea41f01038a980'
SRC = r'D:\AI scan\DSH\_tmp_gxq\source_items_v2.json'

sys.path.insert(0, r'D:\AI scan\DSH\_tmp_gxq')
import ltx_ci_sync as m

src = json.load(open(SRC, encoding='utf-8'))
payload = m.prepare(src)
body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
print('items=%d avatars=%d genres=%d body=%d bytes'
      % (len(payload['items']), len(payload['avatars']), len(payload['genres']), len(body)))

meta = {
    'count': len(payload['items']),
    'updated_at': payload['updated_at'],
    'avatars': len(payload['avatars']),
    'genres': len(payload['genres']),
    'synced_at': int(__import__('time').time() * 1000),
    'via': 'api',
}

def put(key, data, ctype='application/json'):
    url = 'https://api.cloudflare.com/client/v4/accounts/%s/storage/kv/namespaces/%s/values/%s' % (ACC, NS, key)
    r = urllib.request.Request(url, data=data, method='PUT')
    r.add_header('Authorization', 'Bearer ' + TOK)
    r.add_header('Content-Type', ctype)
    try:
        with urllib.request.urlopen(r, timeout=180) as resp:
            return resp.status, resp.read()[:120].decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:300].decode('utf-8', 'replace')

for key, data in (('items_prepared', body),
                  ('items_meta', json.dumps(meta, ensure_ascii=False).encode('utf-8')),
                  ('sync_last', json.dumps({'at': meta['synced_at'], 'ok': True, 'changed': True,
                                            'via': 'api', 'count': meta['count']},
                                           ensure_ascii=False).encode('utf-8'))):
    st, txt = put(key, data)
    print('%-16s -> %d %s' % (key, st, txt.encode('ascii', 'replace').decode('ascii')))
