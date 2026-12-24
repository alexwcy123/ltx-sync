# -*- coding: utf-8 -*-
"""从 CI 抓取的 prepared JSON 构建 lite 站三份数据（索引/媒体/链接压缩）。

用法: python build_lite_data.py prepared.json
输出（当前目录）：items_idx.json / items_med.json / items_links.json

逻辑与本地 build_data.py + build_links.py 一致：
- 索引：列式 + 字典表（hosts/actors/makers/urls/genres），cover 拆 [hostIdx,path,w]
- 媒体：截图索引
- 链接：模式表 + tracker 表压缩，逐条回环校验，不一致退化为原串
"""
import gzip
import io
import json
import re
import sys
import urllib.parse as up

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

SRC = sys.argv[1] if len(sys.argv) > 1 else 'prepared.json'
OUT_IDX = 'items_idx.json'
OUT_MED = 'items_med.json'
OUT_LNK = 'items_links.json'

PAT = re.compile(r'/img\?u=([^&]+)&w=(\d+)$')
ED2K = re.compile(r'ed2k://\|file\|(.*)\|(\d+)\|([0-9A-Fa-f]{32})\|/$')

hosts, hidx = [], {}
actors, aidx = [], {}
makers, midx = [], {}
urls, uidx = [], {}
pats, pidx = [], {}
trs, tidx = [], {}


def put(tbl, idx, v):
    if not v:
        return -1
    if v in idx:
        return idx[v]
    idx[v] = len(tbl)
    tbl.append(v)
    return idx[v]


def split_img(v):
    """图片字段一律保留原始 URL 字符串。

    历史实现会把 /img?u=...&w=... 拆成 [hostIdx, path, w] 三元组，前端再拼回
    /img 代理；但 Worker 的 /img 依赖 Cloudflare 图像变换（cf.image），对
    jdbstatic / dmm / javfree 全部返回 upstream 429（实测 20%~76% 失败率），
    而浏览器直连这些图源 100% 成功。因此现在直接透传原始 URL，
    imgUrl() 对字符串原样返回，走浏览器直连。
    """
    if not isinstance(v, str):
        return v or ''
    return v


def q2(v):
    return up.quote(v, safe='')


def enc_link(code, u):
    m = ED2K.match(u)
    if m:
        name, size, h = m.groups()
        ptn = name.replace(code, '\x00') if code else name
        return ['e', put(pats, pidx, ptn), int(size), h.lower()]
    if u.startswith('magnet:'):
        q = up.parse_qs(up.urlparse(u).query, keep_blank_values=True)
        if set(q.keys()) - {'xt', 'dn', 'tr'}:
            return None
        xt = (q.get('xt') or [''])[0]
        if not xt.startswith('urn:btih:'):
            return None
        dn = (q.get('dn') or [''])[0]
        tr = tuple(q.get('tr') or [])
        if not tr:
            # 没有 tracker 的 magnet 不能走表压缩：put() 对空值返回 -1，
            # 之后 rebuild() 会访问 trs[-1]，在 trs 为空时抛 IndexError。
            return None
        return ['m', xt, dn, put(trs, tidx, tr)]
    return None


def rebuild(x, code):
    if x[0] == 'e':
        ptn = pats[x[1]]
        name = ptn.replace('\x00', code) if code else ptn
        return 'ed2k://|file|%s|%d|%s|/' % (name, x[2], x[3].upper())
    if x[0] == 'm':
        if x[3] >= len(trs):
            return None
        parts = ['xt=' + x[1]]
        if x[2]:
            parts.append('dn=' + q2(x[2]))
        for t in trs[x[3]]:
            parts.append('tr=' + q2(t))
        return 'magnet:?' + '&'.join(parts)
    return x[1]


j = json.load(open(SRC, encoding='utf-8'))
items = j['items']
gmap = j.get('genres') or {}

rows = []
med = []
lrows = []
lstat = {'e': 0, 'm': 0, 'r': 0}
for it in items:
    code = it.get('code', '')
    t = it.get('title_zh') or it.get('title') or ''
    if t == code:
        t = ''
    a = [put(actors, aidx, x) for x in (it.get('actors') or [])]
    mk = put(makers, midx, it.get('maker'))
    ur = put(urls, uidx, it.get('url'))
    rows.append([
        code, t, it.get('date', ''), mk, a, it.get('genres') or [],
        split_img(it.get('cover')), round(it.get('score') or 0, 2), it.get('votes') or 0,
        ur, it.get('added_at') or 0, 1 if it.get('subtitle') else 0,
    ])
    med.append(split_img(it.get('shot')))

    lrow = []
    for u in (it.get('links') or []):
        x = enc_link(code, u)
        if x is not None and rebuild(x, code) != u:
            x = None
        if x is None:
            x = ['r', u]
        lstat[x[0]] = lstat.get(x[0], 0) + 1
        lrow.append(x)
    lrows.append(lrow)

idx = {'v': 3, 'u': j.get('updated_at'), 'h': hosts, 'a': actors, 'm': makers,
       'l': urls, 'g': gmap, 'r': rows}
medp = {'v': 3, 'p': med}
lnkp = {'v': 3, 'n': pats, 't': trs, 'r': lrows}

si = json.dumps(idx, ensure_ascii=False, separators=(',', ':'))
sm = json.dumps(medp, ensure_ascii=False, separators=(',', ':'))
sl = json.dumps(lnkp, ensure_ascii=False, separators=(',', ':'))
open(OUT_IDX, 'w', encoding='utf-8').write(si)
open(OUT_MED, 'w', encoding='utf-8').write(sm)
open(OUT_LNK, 'w', encoding='utf-8').write(sl)

print('index raw=%d gz9=%d' % (len(si.encode()), len(gzip.compress(si.encode(), 9))))
print('media raw=%d gz9=%d' % (len(sm.encode()), len(gzip.compress(sm.encode(), 9))))
print('links raw=%d gz9=%d' % (len(sl.encode()), len(gzip.compress(sl.encode(), 9))))
print('rows=%d hosts=%d actors=%d makers=%d urls=%d patterns=%d trackerSets=%d'
      % (len(rows), len(hosts), len(actors), len(makers), len(urls), len(pats), len(trs)))
print('link encoded=', lstat)

bad = 0
for it, row in zip(items, lrows):
    orig = it.get('links') or []
    got = [rebuild(x, it.get('code') or '') for x in row]
    if orig != got:
        bad += 1
print('roundtrip mismatches = %d / %d' % (bad, len(lrows)))
if bad:
    raise SystemExit('链接回环校验失败，中止')
