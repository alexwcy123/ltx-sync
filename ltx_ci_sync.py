# -*- coding: utf-8 -*-
"""
ltx_ci_sync.py —— 纯 CDP 方案：启动真实 Edge/Chrome → 过 Turnstile → 抓源站 → 写 KV

不依赖 playwright（其启动方式会被 Turnstile 识别为自动化）。
实测：Start-Process 启动的真实 Edge + 全新 profile，约 20-30 秒即可通过验证。

用法:
  python ltx_ci_sync.py --grab-only                 # 只抓取，输出 source_items.json
  python ltx_ci_sync.py --cf-token <TOKEN>          # 抓取 + 直接调 Cloudflare API 写 KV
  python ltx_ci_sync.py --cdp-port 9225             # 抓取 + 用已登录的 dash 浏览器写 KV
"""
import argparse, base64, json, os, re, shutil, socket, struct, subprocess, sys, tempfile, time, io
import urllib.request, urllib.error

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

ACCOUNT = 'a8be8af0c3adf60e25b8fe97afaa1bc4'
NS = '26d878f924654895a3ea41f01038a980'
SRC = 'https://ltxlib.dpdns.org/'
IMG_HOSTS = ['jdbstatic.com', 'javfree.me', 'javstore.net', 'pixhost.to']

# ---------------------------------------------------------------- CDP 客户端
class CDP:
    def __init__(self, port, hint):
        self.port = port
        self.hint = hint
        self.sock = None
        self._connect()

    def _connect(self):
        data = json.load(urllib.request.urlopen(
            'http://127.0.0.1:%d/json' % self.port, timeout=10))
        page = None
        for t in data:
            if t.get('type') == 'page' and self.hint in t.get('url', ''):
                page = t
                break
        if not page:
            raise RuntimeError('找不到目标标签 hint=%s' % self.hint)
        wsurl = page['webSocketDebuggerUrl']
        path = wsurl.split(str(self.port), 1)[1]

        s = socket.create_connection(('127.0.0.1', self.port), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        req = ('GET %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nUpgrade: websocket\r\n'
               'Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n'
               'Sec-WebSocket-Version: 13\r\n\r\n') % (path, self.port, key)
        s.sendall(req.encode())
        resp = b''
        while b'\r\n\r\n' not in resp:
            resp += s.recv(4096)
        if b'101' not in resp.split(b'\r\n')[0]:
            raise RuntimeError('WebSocket 握手失败')
        self.sock = s

    def _send(self, payload, opcode=1):
        n = len(payload)
        hdr = bytearray([0x80 | opcode])
        mask = os.urandom(4)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack('>H', n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack('>Q', n))
        hdr.extend(mask)
        self.sock.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def _recv_exact(self, n):
        buf = b''
        while len(buf) < n:
            c = self.sock.recv(min(n - len(buf), 1 << 20))
            if not c:
                raise EOFError('socket closed')
            buf += c
        return buf

    def _recv(self):
        h = self._recv_exact(2)
        opcode = h[0] & 0x0f
        masked = h[1] & 0x80
        n = h[1] & 0x7f
        if n == 126:
            n = struct.unpack('>H', self._recv_exact(2))[0]
        elif n == 127:
            n = struct.unpack('>Q', self._recv_exact(8))[0]
        mask = self._recv_exact(4) if masked else None
        d = self._recv_exact(n)
        if mask:
            d = bytes(b ^ mask[i % 4] for i, b in enumerate(d))
        return opcode, d

    def eval(self, expr, timeout=300):
        self.sock.settimeout(timeout + 30)
        msg = json.dumps({'id': 1, 'method': 'Runtime.evaluate',
                          'params': {'expression': expr, 'awaitPromise': True,
                                     'returnByValue': True, 'timeout': timeout * 1000}})
        self._send(msg.encode('utf-8'))
        while True:
            op, d = self._recv()
            if op == 1:
                obj = json.loads(d)
                if obj.get('id') == 1:
                    res = obj.get('result', {})
                    if 'exceptionDetails' in res:
                        raise RuntimeError('JS 异常: %s' %
                                           res['exceptionDetails'].get('text', '')[:200])
                    return res.get('result', {}).get('value')
            elif op == 8:
                raise RuntimeError('WebSocket 被关闭')

    def send(self, method, params=None, timeout=60):
        """通用 CDP 调用。Turnstile 的 iframe 是跨域的，无法用 JS 点击，
        必须用 Input.dispatchMouseEvent 投递真实鼠标事件到坐标。"""
        self.sock.settimeout(timeout + 15)
        msg = json.dumps({'id': 2, 'method': method, 'params': params or {}})
        self._send(msg.encode('utf-8'))
        while True:
            op, d = self._recv()
            if op == 1:
                obj = json.loads(d)
                if obj.get('id') == 2:
                    if 'error' in obj:
                        raise RuntimeError('CDP %s: %s' % (method, str(obj['error'])[:200]))
                    return obj.get('result', {})
            elif op == 8:
                raise RuntimeError('WebSocket 被关闭')

    def click_at(self, x, y):
        for t in ('mousePressed', 'mouseReleased'):
            self.send('Input.dispatchMouseEvent', {
                'type': t, 'x': x, 'y': y, 'button': 'left',
                'clickCount': 1, 'buttons': 1 if t == 'mousePressed' else 0,
            })

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


# ---------------------------------------------------------------- 浏览器启动
EDGE_PATHS = [
    r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
    r'C:\Program Files\Microsoft\Edge\Application\msedge.exe',
]
CHROME_PATHS = [
    r'C:\Program Files\Google\Chrome\Application\chrome.exe',
    r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
    '/usr/bin/google-chrome', '/usr/bin/chromium',
]


def find_browser():
    for p in EDGE_PATHS + CHROME_PATHS:
        if os.path.exists(p):
            return p
    raise RuntimeError('找不到 Edge 或 Chrome')


def launch(port, profile_dir):
    exe = find_browser()
    args = [exe,
            '--user-data-dir=%s' % profile_dir,
            '--remote-debugging-port=%d' % port,
            '--no-first-run', '--no-default-browser-check',
            '--disable-blink-features=AutomationControlled',
            '--window-size=1440,900',
            SRC]
    print('    启动 %s' % os.path.basename(exe))
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for i in range(40):
        time.sleep(1.5)
        try:
            urllib.request.urlopen('http://127.0.0.1:%d/json/version' % port, timeout=3).read()
            print('    CDP 就绪（%.0fs）' % ((i + 1) * 1.5))
            return proc
        except Exception:
            pass
    raise RuntimeError('CDP 端口 %d 未就绪' % port)


# ---------------------------------------------------------------- 抓取逻辑
SESS_PROBE = """(async()=>{const kp=await crypto.subtle.generateKey({name:'ECDH',namedCurve:'P-256'},false,['deriveBits']);
const raw=new Uint8Array(await crypto.subtle.exportKey('raw',kp.publicKey));
let s='';for(const n of raw)s+=String.fromCharCode(n);
const pub=btoa(s).replace(/\\+/g,'-').replace(/\\//g,'_').replace(/=+$/,'');
const r=await fetch('/api/crypto/session',{method:'POST',credentials:'include',
  headers:{'Content-Type':'application/json'},body:JSON.stringify({v:1,publicKey:pub})});
return String(r.status);})()"""

GRAB = r"""(async()=>{
  const Ds='ltx-api-response-v1';
  const enc=new TextEncoder();const ks=e=>enc.encode(e);
  const b64u=u8=>{let s='';for(const n of u8)s+=String.fromCharCode(n);return btoa(s).replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,'')};
  const unb64u=str=>{const t=atob(str.replace(/-/g,'+').replace(/_/g,'/')+'='.repeat((4-str.length%4)%4));const n=new Uint8Array(t.length);for(let i=0;i<t.length;i++)n[i]=t.charCodeAt(i);return n};
  const As=(e,t,n,r,i,a)=>ks(JSON.stringify([Ds,e,t,n.toUpperCase(),r,i,a]));
  const js=e=>ks(`${Ds}:${e}`);
  const dec=new TextDecoder('utf-8',{fatal:true});
  const sleep=ms=>new Promise(r=>setTimeout(r,ms));
  async function fetchRetry(url,opts,label){
    const MAX=6;
    const RETRY=[429,500,502,503,504];
    for(let i=0;i<MAX;i++){
      const resp=await fetch(url,opts);
      if(RETRY.indexOf(resp.status)<0) return resp;
      let wait;
      const ra=resp.headers.get('retry-after');
      if(ra && /^\d+$/.test(ra.trim())) wait=parseInt(ra.trim(),10)*1000;
      else wait=Math.min(30000,1500*Math.pow(2,i));
      wait+=Math.floor(Math.random()*800);
      await resp.text().catch(()=>{});
      await sleep(wait);
    }
    throw new Error(label+' 仍返回 '+RETRY.join('/')+'（重试'+MAX+'次未恢复）');
  }
  async function makeSession(){
    const kp=await crypto.subtle.generateKey({name:'ECDH',namedCurve:'P-256'},false,['deriveBits']);
    const pub=b64u(new Uint8Array(await crypto.subtle.exportKey('raw',kp.publicKey)));
    const sr=await fetchRetry('/api/crypto/session',{method:'POST',credentials:'include',headers:{'Content-Type':'application/json'},body:JSON.stringify({v:1,publicKey:pub})},'session');
    if(sr.status!==200) throw new Error('session '+sr.status);
    const sj=await sr.json();
    const impPub=await crypto.subtle.importKey('raw',unb64u(sj.publicKey),{name:'ECDH',namedCurve:'P-256'},false,[]);
    const bits=await crypto.subtle.deriveBits({name:'ECDH',public:impPub},kp.privateKey,256);
    const hk=await crypto.subtle.importKey('raw',bits,'HKDF',false,['deriveKey']);
    const key=await crypto.subtle.deriveKey({name:'HKDF',hash:'SHA-256',salt:unb64u(sj.salt),info:js(sj.sid)},hk,{name:'AES-GCM',length:256},false,['decrypt']);
    return {sid:sj.sid,key,expiresAt:sj.expiresAt};
  }
  async function grab(sess,method,path,bodyObj){
    const rid=b64u(crypto.getRandomValues(new Uint8Array(16)));
    const headers=new Headers();
    headers.set('X-LTX-Session',sess.sid);headers.set('X-LTX-Request',rid);
    if(bodyObj!==undefined) headers.set('Content-Type','application/json');
    const init={credentials:'include',headers,method};
    if(bodyObj!==undefined) init.body=JSON.stringify(bodyObj);
    const resp=await fetchRetry(path,init,'grab '+path);
    const ct=(resp.headers.get('content-type')||'').split(';')[0].trim().toLowerCase();
    if(ct!=='application/vnd.ltx.encrypted+json') throw new Error('ct='+ct+' status='+resp.status);
    const ej=await resp.json();
    const aad=As(sess.sid,rid,method,path,resp.status,ej.encoding);
    let s=await crypto.subtle.decrypt({name:'AES-GCM',iv:unb64u(ej.iv),additionalData:aad},sess.key,unb64u(ej.body));
    if(ej.encoding==='gzip') s=await new Response(new Blob([s]).stream().pipeThrough(new DecompressionStream('gzip'))).arrayBuffer();
    return JSON.parse(dec.decode(s));
  }
  let sess=await makeSession();
  const first=await grab(sess,'GET','/api/items?limit=100&offset=0');
  const total=first.total||first.catalogTotal||0;
  const all=[];
  for(let off=0;off<total;off+=100){
    let b;
    if(off===0) b=first;
    else{ await sleep(250+Math.floor(Math.random()*250));
          if(Date.now()>sess.expiresAt-5000) sess=await makeSession();
          b=await grab(sess,'GET','/api/items?limit=100&offset='+off); }
    for(const it of b.items) all.push(it);
  }
  const m=first;
  (window.__LTX_DIAG__=window.__LTX_DIAG__||[]);
  const D=(...a)=>{ window.__LTX_DIAG__.push(a.map(x=>typeof x==='string'?x:JSON.stringify(x)).join(' ').slice(0,700)); };
  let claims={};
  try{
    const codes=[];
    for(const it of all){
      if(it.link) continue;
      if(it.resources && it.resources.length){
        const r0=it.resources[0];
        if(r0 && r0.id) codes.push({code:it.code,resourceId:r0.id});
      } else if(it.hasLink || it.linkId){
        codes.push(it.linkId?{code:it.code,resourceId:it.linkId}:{code:it.code});
      }
    }
    D('CLAIM_CODES',codes.length,'sample',codes.slice(0,3));
    if(codes.length){
      const probe=await grab(sess,'POST','/api/resources/claim',{items:codes.slice(0,3)});
      D('CLAIM_PROBE',probe);
    }
    for(let i=0;i<codes.length;i+=100){
      const batch=codes.slice(i,i+100);
      if(Date.now()>sess.expiresAt-5000) sess=await makeSession();
      const cr=await grab(sess,'POST','/api/resources/claim',{items:batch});
      for(const r of (cr.results||[])){
        if(r && r.code && r.link) claims[r.code+'|'+(r.resourceId||'')]=r.link;
      }
      if(i+100<codes.length) await sleep(250+Math.floor(Math.random()*250));
    }
  }catch(e){ claims={}; D('CLAIM_ERR',String(e)); }
  try{
    const er=await fetch('/api/export',{credentials:'include'});
    const et=await er.text();
    D('EXPORT_PROBE','status='+er.status,'ct='+(er.headers.get('content-type')||''),'len='+et.length,'head='+et.slice(0,300).replace(/\s+/g,' '));
  }catch(e){ D('EXPORT_ERR',String(e)); }
  for(const it of all){
    if(!it.link){
      const r0=(it.resources && it.resources[0]) || {};
      it.link = claims[it.code+'|'+(r0.id||'')] || claims[it.code+'|'] || '';
    }
  }
  D('CLAIMS_TOTAL',Object.keys(claims).length);
  return JSON.stringify({items:all,snapshot:m.snapshot,total:total,updated_at:m.updated_at,
    actors:m.actors,genres:m.genres,avatars:m.avatars,statusCounts:m.statusCounts,
    actorCounts:m.actorCounts,genreCounts:m.genreCounts,makerCounts:m.makerCounts,
    typeCounts:m.typeCounts,actorTotals:m.actorTotals,genreTotals:m.genreTotals,
    subCount:m.subCount,nyaa:m.nyaa,catalogTotal:m.catalogTotal,baseTotal:m.baseTotal,
    hasPending:m.hasPending,detailsPending:m.detailsPending,diag:window.__LTX_DIAG__||[]});
})()"""


TURNSTILE_BOX = r"""(function(){
  // Turnstile 的 iframe 与 .hc-widget 都可能位于 shadow root 内，普通 querySelector 找不到。
  // 这里递归遍历所有 shadow root，收集所有可能的验证容器与 iframe 矩形。
  function walk(root, out, depth){
    if(!root || depth > 6) return;
    var els = [];
    try { els = root.querySelectorAll('*'); } catch(e){ return; }
    for(var i=0;i<els.length;i++){
      var el = els[i];
      var cls = (el.className && el.className.toString) ? el.className.toString() : '';
      var tag = el.tagName ? el.tagName.toLowerCase() : '';
      var isCand = (tag === 'iframe') || /hc-widget|human-check|turnstile|cf-turnstile/.test(cls);
      if(isCand){
        var r = el.getBoundingClientRect();
        var cs = getComputedStyle(el);
        out.push({
          tag: tag, cls: cls.slice(0,60),
          x: r.left + r.width/2, y: r.top + r.height/2,
          w: Math.round(r.width), h: Math.round(r.height),
          vis: r.width > 4 && r.height > 4 && cs.display !== 'none' && cs.visibility !== 'hidden',
          src: (el.src || '').slice(0, 70)
        });
      }
      if(el.shadowRoot) walk(el.shadowRoot, out, depth + 1);
    }
  }
  var out = [];
  walk(document, out, 0);

  // 年龄门 / 免责声明：首次用全新 profile 访问会先停在这一屏，
  // 必须点「同意」才会渲染 Turnstile。
  var btns = [];
  var all = document.querySelectorAll('button,a,[role=button],input[type=button],input[type=submit]');
  for(var j=0;j<all.length;j++){
    var b = all[j];
    var t = (b.textContent || b.value || '').trim().replace(/\s+/g,' ');
    if(!t) continue;
    var rr = b.getBoundingClientRect();
    var bcs = getComputedStyle(b);
    if(rr.width < 4 || rr.height < 4) continue;
    if(bcs.display === 'none' || bcs.visibility === 'hidden') continue;
    btns.push({t: t.slice(0,50), x: rr.left + rr.width/2, y: rr.top + rr.height/2,
               w: Math.round(rr.width), h: Math.round(rr.height)});
  }

  return JSON.stringify({
    cands: out.slice(0, 12),
    n: out.length,
    btns: btns.slice(0, 15),
    nb: btns.length,
    title: document.title.slice(0,60),
    bodyLen: document.body ? document.body.innerHTML.length : 0,
    txt: (document.body ? document.body.innerText : '').slice(0, 120).replace(/\s+/g,' ')
  });
})()"""

# 年龄门「同意」按钮的特征词（中英日）
GATE_RE = re.compile(
    r'(i\s*agree|agree|accept|enter|continue|proceed|yes|confirm|'
    r'同意|进入|继续|确认|我已满|已满18|我已知晓|接受|'
    r'同意する|入る|確認)', re.I)
# 反向特征：这些词是「离开」，绝不能点
LEAVE_RE = re.compile(r'(leave|exit|go\s*back|离开|退出|返回|去(别处)?|no\b|不同意)', re.I)


def wait_turnstile(cdp, max_wait=300):
    """等 Turnstile 通过。

    2026-12-08 17:13 UTC 起源站给所有 /api/* 加了人机验证门禁：
      POST /api/crypto/session -> 403 {"error":"请先完成人机验证","reason":"verify",
                                       "sitekey":"0x4AAAAAAGBeK1fYUja428JN"}
    页面加载后会自动渲染 Turnstile；若处于交互模式需要点击一次。
    iframe 是跨域的，JS 点不到，必须用 Input.dispatchMouseEvent 投递真实鼠标事件。
    """
    t0 = time.time()
    last = None
    clicks = 0
    gate_done = False
    dumped = False
    while time.time() - t0 < max_wait:
        try:
            last = cdp.eval(SESS_PROBE, timeout=40)
        except Exception as e:
            last = 'E:%s' % str(e)[:60]
        if last == '200':
            print('    Turnstile 通过（%.0fs，点击 %d 次）' % (time.time() - t0, clicks))
            return True

        if last in ('403', '428'):
            try:
                raw = cdp.eval(TURNSTILE_BOX, timeout=30) or '{}'
                info = json.loads(raw)
                if not dumped:
                    print('    DOM: %s' % json.dumps(info, ensure_ascii=False)[:700])
                    dumped = True

                # 1) 先过年龄门：全新 profile 首访停在 18+ 免责页，Turnstile 还没渲染
                if not gate_done:
                    btns = info.get('btns') or []
                    pick = None
                    for b in btns:
                        t = b.get('t', '')
                        if LEAVE_RE.search(t):
                            continue
                        if GATE_RE.search(t):
                            pick = b
                            break
                    # 兜底：只有一个按钮时直接点它
                    if not pick and len(btns) == 1 and not LEAVE_RE.search(btns[0].get('t', '')):
                        pick = btns[0]
                    if pick:
                        cdp.click_at(pick['x'], pick['y'])
                        gate_done = True
                        clicks += 1
                        print('    点击年龄门「%s」@(%.0f,%.0f)'
                              % (pick.get('t', '')[:24], pick['x'], pick['y']))
                        time.sleep(5)
                        continue

                # 2) 再过 Turnstile：点击可见的验证容器
                cands = [c for c in info.get('cands', []) if c.get('vis')]
                if cands and clicks < 10:
                    c = cands[0]
                    cdp.click_at(c['x'], c['y'])
                    clicks += 1
                    print('    点击验证框 #%d <%s class=%s> @(%.0f,%.0f) %dx%d'
                          % (clicks, c.get('tag'), c.get('cls', '')[:24],
                             c['x'], c['y'], c['w'], c['h']))
                    time.sleep(6)
                    continue
            except Exception as e:
                print('    交互失败: %s' % str(e)[:80])

        time.sleep(4)
    print('    Turnstile 未通过，最后状态=%s（点击 %d 次，年龄门=%s）'
          % (last, clicks, gate_done))
    return False


# ---------------------------------------------------------------- 格式转换
def wrap_img(u, w):
    """保留图源原始 URL，不再包成 /img 代理。

    2026-12-09 实测：Worker 的 /img 走 Cloudflare 图像变换（cf.image），
    对 c0.jdbstatic.com / pics.dmm.co.jp / cf.javfree.me 一律返回 upstream 429，
    20%~76% 的封面因此显示不出来；而浏览器 <img> 直连这些图源 100% 成功
    （CDP 实测 naturalWidth 800/1200）。前端 imgUrl() 对字符串型 cover 原样返回，
    所以这里必须给原始 URL，代理仅作为历史兼容保留在 Worker 里。
    """
    if not isinstance(u, str) or not u.startswith(('http://', 'https://')):
        return u
    return u


def extract_links(it):
    """从源站条目中提取所有磁力/电驴链接。

    2026-12-28 起源站 /api/items 的顶层 link 字段变为空，链接改放在
    resources / links 等嵌套字段中；此处统一收集并去重，兼容旧结构。
    """
    cands = []
    def add(v):
        if isinstance(v, str):
            v = v.strip()
            if v.startswith(('magnet:', 'ed2k://')) and v not in cands:
                cands.append(v)
        elif isinstance(v, (list, tuple)):
            for x in v:
                add(x)
        elif isinstance(v, dict):
            for k in ('link', 'url', 'magnet', 'ed2k', 'href', 'uri'):
                if k in v:
                    add(v[k])
            add(v.get('links'))
            add(v.get('resources'))
    for k in ('link', 'links', 'magnet', 'ed2k', 'download', 'resources', 'torrents'):
        if k in it:
            add(it[k])
    return cands


def prepare(src):
    out = []
    for it in src['items']:
        lks = extract_links(it)
        out.append({
            'code': it.get('code', ''),
            'title': it.get('title', ''),
            'title_zh': it.get('title_zh', ''),
            'actors': it.get('actors') or [],
            'date': it.get('date', ''),
            'maker': it.get('maker', ''),
            'cover': wrap_img(it.get('cover', ''), 480),
            'url': it.get('url', ''),
            'score': it.get('score', 0),
            'votes': it.get('votes', 0),
            'links': lks,
            'pending_links': [],
            'pending': bool(it.get('linkPending')),
            'shot': wrap_img(it.get('shot', ''), 1200),
            'missing': bool(it.get('missing')),
            'waiting': bool(it.get('waiting')),
            'added_at': it.get('added_at', 0),
            'director': it.get('director', ''),
            'genres': it.get('genres') or [],
            'subtitle': it.get('subtitle', ''),
        })
    out.sort(key=lambda x: x.get('added_at', 0), reverse=True)
    av = {k: wrap_img(v, 96) for k, v in (src.get('avatars') or {}).items()}
    return {
        'items': out,
        'updated_at': src.get('updated_at'),
        'nyaa': src.get('nyaa') if isinstance(src.get('nyaa'), dict) else {},
        'avatars': av,
        'genres': src.get('genres') or {},
    }


# ---------------------------------------------------------------- 写 KV
def put_kv_api(token, payload):
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    meta = {'count': len(payload['items']), 'total': len(payload['items']),
            'updated_at': payload['updated_at'],
            'avatars': len(payload['avatars']), 'genres': len(payload['genres']),
            'synced_at': int(time.time() * 1000), 'built_at': int(time.time() * 1000),
            'source': SRC, 'by': 'ci', 'via': 'api'}
    last = {'at': int(time.time() * 1000), 'ok': True, 'changed': True, 'via': 'api',
            'count': len(payload['items']), 'total': len(payload['items']),
            'updated_at': payload['updated_at']}
    for key, data in (('items_prepared', body),
                      ('items_meta', json.dumps(meta).encode()),
                      ('sync_last', json.dumps(last).encode())):
        url = 'https://api.cloudflare.com/client/v4/accounts/%s/storage/kv/namespaces/%s/values/%s' % (
            ACCOUNT, NS, key)
        r = urllib.request.Request(url, data=data, method='PUT')
        r.add_header('Authorization', 'Bearer ' + token)
        r.add_header('Content-Type', 'application/json')
        try:
            with urllib.request.urlopen(r, timeout=180) as resp:
                print('    %s -> %d %s' % (key, resp.status, resp.read()[:80].decode('utf-8', 'replace')))
        except urllib.error.HTTPError as e:
            raise RuntimeError('PUT %s 失败 %d %s' % (key, e.code, e.read()[:200]))


def put_kv_cdp(port, payload):
    cdp = CDP(port, 'dash.cloudflare.com')
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    meta = json.dumps({'count': len(payload['items']), 'total': len(payload['items']),
                       'updated_at': payload['updated_at'],
                       'avatars': len(payload['avatars']), 'genres': len(payload['genres']),
                       'synced_at': int(time.time() * 1000),
                       'built_at': int(time.time() * 1000), 'source': SRC,
                       'by': 'cdp', 'via': 'cdp'})
    last = json.dumps({'at': int(time.time() * 1000), 'ok': True, 'changed': True, 'via': 'cdp',
                       'count': len(payload['items']), 'total': len(payload['items']),
                       'updated_at': payload['updated_at']})
    js = """(async()=>{const A='%s',N='%s';
const put=async(k,v)=>{const r=await fetch(`/api/v4/accounts/${A}/storage/kv/namespaces/${N}/values/${k}`,
  {method:'PUT',credentials:'include',headers:{'Content-Type':'application/json'},body:v});
  return r.status;};
const o={};o.prepared=await put('items_prepared',%s);
o.meta=await put('items_meta',%s);o.last=await put('sync_last',%s);
return JSON.stringify(o);})()""" % (ACCOUNT, NS, json.dumps(body), json.dumps(meta), json.dumps(last))
    res = cdp.eval(js, timeout=300)
    cdp.close()
    print('    KV 写入结果: %s' % res)


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--grab-only', action='store_true')
    ap.add_argument('--cf-token', default=os.environ.get('CF_API_TOKEN'))
    ap.add_argument('--cdp-port', type=int, default=0)
    ap.add_argument('--out', default='source_items.json')
    ap.add_argument('--prepared-out', default='', help='把转换后的 prepared 数据落成 JSON，供 lite 索引构建使用')
    ap.add_argument('--page-out', default='', help='诊断用：把源站页面 HTML 写到文件')
    ap.add_argument('--port', type=int, default=9333)
    ap.add_argument('--keep-browser', action='store_true')
    args = ap.parse_args()

    profile = tempfile.mkdtemp(prefix='ltx-ci-')
    proc = None
    try:
        print('[1] 启动浏览器')
        proc = launch(args.port, profile)

        print('[2] 等待 Turnstile')
        cdp = CDP(args.port, 'ltxlib.dpdns.org')
        if not wait_turnstile(cdp):
            raise SystemExit('Turnstile 未通过，无法抓取')

        if args.page_out:
            import re as _re
            html = cdp.eval("document.documentElement.outerHTML", timeout=120)
            with open(args.page_out, 'w', encoding='utf-8', newline='') as f:
                f.write(html)
            print('    已保存页面 HTML %s（%d 字符）' % (args.page_out, len(html)))
            assets = sorted(set(_re.findall(r'/assets/[A-Za-z0-9_\-.]+\.js', html)))
            print('    发现 %d 个 JS 资源: %s' % (len(assets), ', '.join(assets[:8])))
            for k, a in enumerate(assets[:12]):
                js = cdp.eval("(async()=>{var r=await fetch(%s);return r.ok?await r.text():'ERR '+r.status;})()" % json.dumps(a),
                              timeout=120)
                fn = args.page_out + '.asset%d.js' % k
                with open(fn, 'w', encoding='utf-8', newline='') as f:
                    f.write(js)
                print('    %s -> %s (%d 字符)' % (a, fn, len(js)))
            seen = set()
            for kw in ('/api/', 'linkId', 'resources', 'hasLink'):
                for m in list(_re.finditer(_re.escape(kw), html))[:8]:
                    frag = html[max(0, m.start() - 90):m.start() + 170].replace('\n', ' ')
                    if frag[:60] not in seen:
                        seen.add(frag[:60])
                        print('    [%s] %s' % (kw, frag[:260]))

        print('[3] 抓取源站数据')
        raw = cdp.eval(GRAB, timeout=600)
        cdp.close()
        d = json.loads(raw)
        print('    items=%d updated_at=%s diag=%s' % (
            len(d['items']), d['updated_at'], json.dumps(d.get('diag', []), ensure_ascii=False)[:2000]))
        with open(args.out, 'w', encoding='utf-8', newline='') as f:
            f.write(raw)
        print('    已保存 %s（%d 字节）' % (args.out, os.path.getsize(args.out)))

        if args.grab_only:
            print('完成（仅抓取）')
            return

        print('[4] 转换格式')
        payload = prepare(d)
        print('    %d 条，avatars=%d，genres=%d' % (
            len(payload['items']), len(payload['avatars']), len(payload['genres'])))
        if args.prepared_out:
            with open(args.prepared_out, 'w', encoding='utf-8', newline='') as f:
                json.dump(payload, f, ensure_ascii=False, separators=(',', ':'))
            print('    已保存 prepared %s（%d 字节）'
                  % (args.prepared_out, os.path.getsize(args.prepared_out)))

        print('[5] 写入 KV')
        if args.cf_token:
            put_kv_api(args.cf_token, payload)
        elif args.cdp_port:
            put_kv_cdp(args.cdp_port, payload)
        else:
            raise SystemExit('需要 --cf-token 或 --cdp-port 之一才能写入 KV')
        print('完成。')
    finally:
        if proc and not args.keep_browser:
            try:
                proc.terminate()
            except Exception:
                pass
        time.sleep(1)
        shutil.rmtree(profile, ignore_errors=True)


if __name__ == '__main__':
    main()
