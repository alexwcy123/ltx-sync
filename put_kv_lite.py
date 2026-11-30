# -*- coding: utf-8 -*-
"""把 lite 索引/媒体/链接写入 KV（API 直连，CI 版）。

token 从环境变量 CF_API_TOKEN 读；账户/命名空间可用 CF_ACCOUNT/CF_NS 覆盖。
输入文件为当前目录下的 items_idx.json / items_med.json / items_links.json。
"""
import os
import sys
import urllib.error
import urllib.request

ACC = os.environ.get('CF_ACCOUNT', 'a8be8af0c3adf60e25b8fe97afaa1bc4')
NS = os.environ.get('CF_NS', '26d878f924654895a3ea41f01038a980')
TOKEN = os.environ.get('CF_API_TOKEN', '')
if not TOKEN:
    raise SystemExit('缺少 CF_API_TOKEN 环境变量')
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))

PAIRS = [
    ('items_idx.json', 'items_idx'),
    ('items_med.json', 'items_med'),
    ('items_links.json', 'items_lnk'),
]


def put(path, key):
    data = open(path, 'rb').read()
    url = ('https://api.cloudflare.com/client/v4/accounts/%s/storage/kv/namespaces/%s/values/%s'
           % (ACC, NS, key))
    req = urllib.request.Request(url, data=data, method='PUT', headers={
        'Authorization': 'Bearer ' + TOKEN,
        'Content-Type': 'application/json',
    })
    try:
        with op.open(req, timeout=300) as r:
            return r.status, r.read().decode('utf-8', 'replace')[:200], len(data)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', 'replace')[:400], len(data)


ok = True
for p, k in PAIRS:
    code, txt, n = put(p, k)
    print('%s -> %s (%d bytes) %s' % (k, code, n, txt))
    if code != 200:
        ok = False
if not ok:
    raise SystemExit('lite KV 写入存在失败项')
print('lite KV 写入全部成功')
