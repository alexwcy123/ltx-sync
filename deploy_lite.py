# -*- coding: utf-8 -*-
"""部署 ltx-lite Worker（CI 版）：读当前目录 worker.js / page.js，multipart PUT 到 Workers API。

token 从 CF_API_TOKEN 环境变量读。需要令牌具备 Account › Workers Scripts › Edit。
"""
import io
import json
import os
import sys
import urllib.error
import urllib.request
import uuid

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

ACC = os.environ.get('CF_ACCOUNT', 'a8be8af0c3adf60e25b8fe97afaa1bc4')
NS = os.environ.get('CF_NS', '26d878f924654895a3ea41f01038a980')
TOKEN = os.environ.get('CF_API_TOKEN', '')
NAME = os.environ.get('WORKER_NAME', 'ltx-lite')
if not TOKEN:
    raise SystemExit('缺少 CF_API_TOKEN 环境变量')

op = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def deploy():
    bd = uuid.uuid4().hex
    body = bytearray()

    def add(nm, data, ct='application/javascript+module'):
        body.extend(('--%s\r\n' % bd).encode())
        body.extend(('Content-Disposition: form-data; name="%s"; filename="%s"\r\n' % (nm, nm)).encode())
        body.extend(('Content-Type: %s\r\n\r\n' % ct).encode())
        body.extend(data)
        body.extend(b'\r\n')

    meta = {
        'main_module': 'worker.js',
        'compatibility_date': '2026-11-03',
        'compatibility_flags': ['nodejs_compat'],
        'bindings': [{'type': 'kv_namespace', 'name': 'STORE', 'namespace_id': NS}],
    }
    add('metadata', json.dumps(meta).encode(), 'application/json')
    for f in ('worker.js', 'page.js'):
        add(f, open(f, 'rb').read())
    body.extend(('--%s--\r\n' % bd).encode())

    url = 'https://api.cloudflare.com/client/v4/accounts/%s/workers/scripts/%s' % (ACC, NAME)
    req = urllib.request.Request(url, data=bytes(body), method='PUT', headers={
        'Authorization': 'Bearer ' + TOKEN,
        'Content-Type': 'multipart/form-data; boundary=' + bd,
    })
    try:
        with op.open(req, timeout=300) as r:
            return r.status, json.loads(r.read().decode('utf-8', 'replace'))
    except urllib.error.HTTPError as e:
        txt = e.read().decode('utf-8', 'replace')
        try:
            return e.code, json.loads(txt)
        except Exception:
            return e.code, {'raw': txt[:1200]}


code, res = deploy()
ok = code == 200 and res.get('success')
print('PUT', code, json.dumps(res, ensure_ascii=False)[:600])
if not ok:
    raise SystemExit('Worker 部署失败')
print('Worker 部署成功：%s' % NAME)