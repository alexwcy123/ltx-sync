# -*- coding: utf-8 -*-
"""把 page.html 内联成 page.js 并生成 worker.js（CI 版，读当前目录）。

用法: python build_worker.py
输入: page.html
输出: page.js / worker.js
"""
import io
import json
import os
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

html = open('page.html', encoding='utf-8').read()
page_js = 'export default ' + json.dumps(html, ensure_ascii=False) + ';\n'
open('page.js', 'w', encoding='utf-8', newline='\n').write(page_js)

WORKER = r'''import PAGE from './page.js';

const KEY = 'items_idx';
const KEY_FALLBACK = 'items_lite';
const KEY_FALLBACK2 = 'items_prepared';
const KEY_MEDIA = 'items_med';
const KEY_LINKS = 'items_lnk';
// 图片源白名单。dmm 的 pics.dmm.co.jp 是源站给未转存条目直出的封面，
// 之前漏掉导致这些条目 cover 被 400 拒绝、页面空白。
const IMG_HOSTS = [
  'jdbstatic.com', 'javfree.me', 'javstore.net', 'pixhost.to',
  'dmm.co.jp', 'dmm.com', 'awsimgsrc.dmm.co.jp',
  'pics.dmm.co.jp', 'imgsrc.dmm.co.jp', 'awkb.dmm.co.jp',
];

function hostOk(u) {
  try {
    const h = new URL(u).hostname.toLowerCase();
    return IMG_HOSTS.some(d => h === d || h.endsWith('.' + d));
  } catch (e) {
    return false;
  }
}

const HTML_HEADERS = {
  'content-type': 'text/html; charset=utf-8',
  'cache-control': 'public, max-age=600',
};

// 缓存 key 带 KV 版本号：CI 每次写数据后更新 kv_ver，旧缓存自动失效。
// 避免 KV 已更新但 Cache API 仍返回旧值导致 items/media/links 错位。
async function cacheKey(env, name) {
  const v = (await env.STORE.get('kv_ver')) || '0';
  return new Request('https://cache.internal/' + name + '/' + v, { method: 'GET' });
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const p = url.pathname;

    if (p === '/' || p === '/index.html' || p === '/robots.txt' || p === '/links_backup.json') {
      if (p === '/robots.txt') {
        return new Response('User-agent: *\nDisallow: /\n', {
          headers: { 'content-type': 'text/plain; charset=utf-8', 'cache-control': 'public, max-age=86400' },
        });
      }
      if (p === '/links_backup.json') {
        const raw = await env.STORE.get('links_backup');
        if (!raw) return new Response('{}', {
          headers: { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' },
        });
        return new Response(raw, {
          headers: { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'public, max-age=86400' },
        });
      }
      return new Response(PAGE, { headers: HTML_HEADERS });
    }

    if (p === '/api/items') {
      const cache = caches.default;
      const ck = await cacheKey(env, 'api/items');
      let hit = await cache.match(ck);
      if (hit) return hit;

      let raw = await env.STORE.get(KEY);
      if (!raw) raw = await env.STORE.get(KEY_FALLBACK);
      if (!raw) raw = await env.STORE.get(KEY_FALLBACK2);
      if (!raw) {
        return new Response('{"items":[],"updated_at":0}', {
          status: 200,
          headers: { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' },
        });
      }
      const res = new Response(raw, {
        headers: {
          'content-type': 'application/json; charset=utf-8',
          'cache-control': 'public, max-age=300',
          'access-control-allow-origin': '*',
        },
      });
      ctx.waitUntil(cache.put(ck, res.clone()));
      return res;
    }

    if (p === '/api/media') {
      const cache = caches.default;
      const ck = await cacheKey(env, 'api/media');
      let hit = await cache.match(ck);
      if (hit) return hit;

      const raw = await env.STORE.get(KEY_MEDIA);
      if (!raw) {
        return new Response('{"p":[]}', {
          status: 200,
          headers: { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' },
        });
      }
      const res = new Response(raw, {
        headers: {
          'content-type': 'application/json; charset=utf-8',
          'cache-control': 'public, max-age=86400',
          'access-control-allow-origin': '*',
        },
      });
      ctx.waitUntil(cache.put(ck, res.clone()));
      return res;
    }

    if (p === '/api/links') {
      const cache = caches.default;
      const ck = await cacheKey(env, 'api/links');
      let hit = await cache.match(ck);
      if (hit) return hit;

      const raw = await env.STORE.get(KEY_LINKS);
      if (!raw) {
        return new Response('{"r":[],"n":[],"t":[]}', {
          status: 200,
          headers: { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' },
        });
      }
      const res = new Response(raw, {
        headers: {
          'content-type': 'application/json; charset=utf-8',
          'cache-control': 'public, max-age=86400',
          'access-control-allow-origin': '*',
        },
      });
      ctx.waitUntil(cache.put(ck, res.clone()));
      return res;
    }

    if (p === '/img') {
      const u = url.searchParams.get('u');
      const w = url.searchParams.get('w') || '480';
      if (!u || !hostOk(u)) return new Response('bad request', { status: 400 });

      const cache = caches.default;
      const cacheKeyImg = new Request('https://cache.internal/img/' + w + '/' + encodeURIComponent(u));
      let hit = await cache.match(cacheKeyImg);
      if (hit) return hit;

      const src = new URL(u);
      // 上游 429（jdbstatic 按出口 IP 限流）时退避重试；仍失败则回落到「原图直通」
      // 模式（不加图片变换），实测变换请求更容易被限流。
      const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36';
      const baseHeaders = {
        'user-agent': UA,
        'accept': 'image/webp,image/*,*/*;q=0.8',
        'referer': src.origin + '/',
      };
      const imgOpts = {
        image: { width: parseInt(w, 10) || 480, fit: 'scale-down', quality: 80, format: 'auto' },
        cacheEverything: true,
        cacheTtl: 604800,
      };

      let upstream = null;
      const sleep = ms => new Promise(r => setTimeout(r, ms));
      for (let i = 0; i < 3; i++) {
        upstream = await fetch(u, { headers: baseHeaders, cf: imgOpts });
        if (upstream.status !== 429) break;
        await sleep(400 * (i + 1));
      }
      if (!upstream || !upstream.ok) {
        const raw = await fetch(u, { headers: baseHeaders, cf: { cacheEverything: true, cacheTtl: 604800 } });
        if (raw.ok) {
          const out2 = new Response(raw.body, {
            status: 200,
            headers: {
              'content-type': raw.headers.get('content-type') || 'image/jpeg',
              'cache-control': 'public, max-age=604800, immutable',
            },
          });
          ctx.waitUntil(cache.put(cacheKeyImg, out2.clone()));
          return out2;
        }
        return new Response('upstream ' + (upstream ? upstream.status : '?'), {
          status: 502,
          headers: { 'cache-control': 'public, max-age=60' },
        });
      }

      const out = new Response(upstream.body, {
        status: 200,
        headers: {
          'content-type': upstream.headers.get('content-type') || 'image/jpeg',
          'cache-control': 'public, max-age=604800, immutable',
        },
      });
      ctx.waitUntil(cache.put(cacheKeyImg, out.clone()));
      return out;
    }

    return new Response(PAGE, { headers: HTML_HEADERS });
  },
};
'''
open('worker.js', 'w', encoding='utf-8', newline='\n').write(WORKER)

print('page.js  ', len(page_js.encode()), 'bytes')
print('worker.js', len(WORKER.encode()), 'bytes')