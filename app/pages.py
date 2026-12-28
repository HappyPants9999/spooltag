"""Server-rendered HTML for phones. No JS framework, no external assets."""
import hashlib
import re
from datetime import datetime
from html import escape, unescape
from typing import Optional
from zoneinfo import ZoneInfo

import segno

from .clients import spool_label
from .config import LABEL_SIZES, Settings, valid_timezone
from .store import BAMBUDDY, KLIPPER, Location, Printer

CSS = """
:root{--bg:#f6f6f4;--card:#fff;--fg:#1c1c1a;--dim:#6b6b66;--line:#e2e2dd;--ok:#1f7a3a;--bad:#b3261e;--warn:#8a5a00;--accent:#2f5bd3}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--card:#1e1e1c;--fg:#ecece8;--dim:#9a9a93;--line:#33332f;--ok:#5cc47a;--bad:#ff8a80;--warn:#e8b04a;--accent:#8aa8ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:680px;margin:0 auto;padding:16px}
h1{font-size:1.35rem;margin:.2em 0 .6em}h2{font-size:1.05rem;margin:1.4em 0 .5em;color:var(--dim);font-weight:600}
h3{font-size:1rem;margin:1em 0 .4em}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin:10px 0}
.big{font-size:1.6rem;font-weight:700;margin:.1em 0}
.dim{color:var(--dim)}.ok{color:var(--ok)}.bad{color:var(--bad)}.warn{color:var(--warn)}
.sw{display:inline-block;width:1.1em;height:1.1em;border-radius:50%;border:1px solid var(--line);vertical-align:-.2em;margin-right:.4em}
.tools{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.tool{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px;min-height:96px}
.tool b{font-size:1.1rem}.tool small{display:block;color:var(--dim);overflow-wrap:anywhere}.tool small.warn{color:var(--warn)}
ul.steps,ul.plain{list-style:none;padding:0;margin:.6em 0 0}ul.steps li,ul.plain li{margin:.25em 0}
nav{display:flex;gap:14px;margin-bottom:6px;flex-wrap:wrap}a{color:var(--accent)}
button{font:inherit;padding:6px 10px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--fg);cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
button.danger{color:var(--bad)}
input,select{font:inherit;width:100%;padding:8px 10px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--fg)}
input[type=checkbox]{width:auto;margin-right:.4em}
label{display:block;margin:.5em 0 .2em;font-size:.9rem;color:var(--dim)}label.check{color:var(--fg)}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:0 10px}@media (max-width:420px){.grid2{grid-template-columns:1fr}}
.row{display:flex;gap:10px;align-items:center;justify-content:space-between}
.tag{display:flex;gap:12px;align-items:center}button.copy{margin-top:6px}.tag svg{flex:none;width:96px;height:96px;background:#fff;border-radius:6px}
code{overflow-wrap:anywhere;font-size:.85rem}
details summary{cursor:pointer;color:var(--accent)}
table{border-collapse:collapse;width:100%;font-size:.9rem}td{padding:4px 6px;border-top:1px solid var(--line);vertical-align:top}
[hidden]{display:none!important}
.tabs{display:flex;gap:8px;margin:14px 0 4px}
pre.log{max-height:12em;overflow:auto;font-size:.8rem;background:var(--bg);padding:6px;border-radius:8px;margin:.4em 0 0}
.dbres{display:flex;flex-direction:column;gap:4px;margin-top:6px;max-height:16em;overflow:auto}
.dbres button,button.pick,#fil-suggest button{text-align:left}
button.pick{display:block;width:100%;margin:6px 0;padding:10px}button.pick.on{border-color:var(--accent)}
#fil-suggest button{margin:0 0 8px}
dialog{background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:12px;padding:18px;width:min(92vw,30em)}
dialog::backdrop{background:rgba(0,0,0,.55)}dialog h3{margin-top:0}#write-current{overflow-wrap:anywhere}#write-current:empty{display:none}
dialog .row{justify-content:flex-end;gap:8px;flex-wrap:wrap}
"""


# The only script, served from /static/app.js (the CSP allows no inline script). Confirm dialogs
# read their text from data-confirm, so names are never placed inside JavaScript source.
APP_JS = """
function copyText(t){if(navigator.clipboard&&window.isSecureContext)return navigator.clipboard.writeText(t);
const a=document.createElement('textarea');a.value=t;a.setAttribute('readonly','');a.style.position='fixed';
a.style.opacity='0';document.body.appendChild(a);a.select();a.setSelectionRange(0,t.length);
const ok=document.execCommand('copy');a.remove();return ok?Promise.resolve():Promise.reject()}
document.addEventListener('submit',e=>{const m=e.target.dataset&&e.target.dataset.confirm;
if(m&&!window.confirm(m))e.preventDefault()});
document.querySelectorAll('button.copy').forEach(b=>b.addEventListener('click',()=>{
copyText(b.dataset.url).then(()=>{b.textContent='Copied \u2713';setTimeout(()=>b.textContent='Copy URL',1500)},
()=>{b.textContent='Long-press the URL to copy'})}));
document.querySelectorAll('button.print-now').forEach(b=>b.addEventListener('click',()=>window.print()));
if(document.body.dataset.autoprint)window.addEventListener('load',()=>setTimeout(()=>window.print(),300));
const q=document.getElementById('q');if(q)q.addEventListener('input',e=>{const v=e.target.value.toLowerCase();
document.querySelectorAll('[data-q]').forEach(c=>c.style.display=c.dataset.q.includes(v)?'':'none')});
"""


def versioned(path: str, content: str) -> str:
    """/static/x.js?v=<content hash>: browsers fetch a new script as soon as it changes."""
    return f"{path}?v={hashlib.sha256(content.encode()).hexdigest()[:10]}"


APP_JS_URL = versioned("/static/app.js", APP_JS)


# Favicon and web-app icons (files in app/static/, served from the site root by main.py).
ICON_LINKS = ('<link rel="icon" type="image/png" href="/favicon-96x96.png" sizes="96x96">'
              '<link rel="icon" type="image/svg+xml" href="/favicon.svg">'
              '<link rel="shortcut icon" href="/favicon.ico">'
              '<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">'
              '<link rel="manifest" href="/site.webmanifest">')


def page(title: str, body: str, refresh: Optional[int] = None, script: str = "") -> str:
    """`script`: an extra same-origin script path (e.g. /static/intake.js); never user data."""
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    extra = f'<script src="{escape(script)}" defer></script>' if script else ""
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">{meta}'
            f'<title>{escape(title)}</title>{ICON_LINKS}<style>{CSS}</style>'
            f'<script src="{APP_JS_URL}" defer></script>{extra}</head><body><main>'
            f'<nav><a href="/">Status</a><a href="/scan">Scan</a><a href="/tags">Tags</a><a href="/intake">Add spools</a>'
            f'<a href="/settings">Settings</a></nav>'
            f'{body}</main></body></html>')


def swatch(color: Optional[str]) -> str:
    if not color:
        return ""
    c = "#" + color.lstrip("#")[:8]
    return f'<span class="sw" style="background:{escape(c)}"></span>'


def spool_card(spool: dict) -> str:
    fil = spool.get("filament") or {}
    rem = spool.get("remaining_weight")
    rem_txt = f"{rem:.0f} g left" if isinstance(rem, (int, float)) else ""
    loc = spool.get("location") or "no location"
    return (f'<div class="card"><div class="dim">Spool #{spool["id"]}</div>'
            f'<div class="big">{swatch(fil.get("color_hex"))}{escape(spool_label(spool))}</div>'
            f'<div class="dim">{escape(rem_txt)} · {escape(loc)}</div></div>')


def spool_line(spool: dict) -> str:
    fil = spool.get("filament") or {}
    rem = spool.get("remaining_weight")
    rem_txt = f' <span class="dim">{rem:.0f} g</span>' if isinstance(rem, (int, float)) else ""
    return f'<li>{swatch(fil.get("color_hex"))}#{spool["id"]} {escape(spool_label(spool))}{rem_txt}</li>'


def steps_list(steps: list[tuple[Optional[bool], str]]) -> str:
    look = {True: ("ok", "✓"), False: ("bad", "✗"), None: ("warn", "⚠")}
    items = "".join(f'<li class="{look[ok][0]}">{look[ok][1]} {escape(t)}</li>' for ok, t in steps)
    return f'<ul class="steps">{items}</ul>'


def _wait(timeout: int) -> str:
    return f'Waiting {max(timeout // 60, 1)} min.'


def scanned_spool(spool: dict, timeout: int) -> str:
    return page("Scan a tool or location", f'<h1>Spool scanned</h1>{spool_card(spool)}'
                f'<div class="card"><div class="big">Now scan a tool or storage tag</div>'
                f'<div class="dim">{_wait(timeout)} Scanning another spool replaces this one.</div></div>')


def scanned_tool(target: str, current: Optional[dict], timeout: int) -> str:
    cur = ""
    if current and current.get("spool_id"):
        cur = (f'<div class="dim">Currently: {swatch(current.get("color"))}'
               f'#{current["spool_id"]} {escape(current.get("material") or "")} '
               f'{escape(current.get("name") or "")}</div>')
    return page("Scan a spool", f'<h1>{escape(target)} scanned</h1>'
                f'<div class="card"><div class="big">Now scan a spool tag</div>{cur}'
                f'<div class="dim">{_wait(timeout)}</div></div>')


def location_contents(location: Location, spools: list[dict], error: Optional[str],
                      waiting: Optional[int] = None) -> str:
    head = ""
    if waiting is not None:
        head = (f'<div class="card"><div class="big">Scan a spool to store it here</div>'
                f'<div class="dim">{_wait(waiting)}</div></div>')
    if error:
        body = f'<div class="card bad">{escape(error)}</div>'
    elif spools:
        body = f'<div class="card"><ul class="plain">{"".join(spool_line(s) for s in spools)}</ul></div>'
    else:
        body = '<div class="card dim">No spools here.</div>'
    return page(location.name, f'<h1>{escape(location.name)}</h1>{head}<h2>In this location</h2>{body}')


def done(result, verb: str) -> str:
    unsure = any(ok is None for ok, _ in result.steps)
    head = (f'<h1 class="warn">✓ {escape(verb)}, but check below</h1>' if result.ok and unsure else
            f'<h1 class="ok">✓ {escape(verb)}</h1>' if result.ok else
            f'<h1 class="bad">{escape(verb)} with problems</h1>')
    spool = spool_card(result.spool) if result.spool else ""
    return page(verb if result.ok else "Problem",
                f'{head}<div class="card"><div class="big">→ {escape(result.target)}</div>'
                f'{steps_list(result.steps)}</div>{spool}')


def message(title: str, text: str, bad: bool = False) -> str:
    return page(title, f'<h1 class="{"bad" if bad else ""}">{escape(title)}</h1>'
                f'<div class="card">{escape(text)}</div>')


def printer_grid(printer: Printer, lanes: dict[int, dict], error: Optional[str]) -> str:
    cards = []
    for t in printer.tool_numbers():
        lane = lanes.get(t)
        label = escape(printer.tool_label(t))
        other = (f'<small class="warn">Spoolman: {escape(lane["other_location"])}</small>'
                 if lane and lane.get("other_location") else "")
        if lane and lane.get("spool_id"):
            body = (f'{swatch(lane.get("color"))}<b>{label}</b>'
                    f'<small>#{lane["spool_id"]} {escape(lane.get("vendor_name") or "")} '
                    f'{escape(lane.get("material") or "")}</small>'
                    f'<small>{escape(lane.get("name") or "")}</small>{other}'
                    f'<form method="post" action="/p/{escape(printer.slug)}/tools/{t}/clear" style="margin-top:6px">'
                    f'<button>Clear</button></form>')
        elif lane:
            body = (f'{swatch(lane.get("color"))}<b>{label}</b>'
                    f'<small>{escape(lane.get("material") or "")} (no spool id)</small>')
        else:
            body = f'<b>{label}</b><small>{"unknown" if error else "empty"}</small>'
        cards.append(f'<div class="tool">{body}</div>')
    err = f'<div class="card bad">{escape(error)}</div>' if error else ""
    via = ' <span class="dim">· AMS via Bambuddy</span>' if printer.is_ams else ""
    return f'<h2>{escape(printer.name)}{via}</h2>{err}<div class="tools">{"".join(cards)}</div>'


def clock(ts: float, tz: str = "") -> str:
    when = datetime.fromtimestamp(ts, ZoneInfo(tz)) if tz and valid_timezone(tz) else datetime.fromtimestamp(ts)
    return when.strftime("%m-%d %H:%M")


def status(grids: list[str], locations: list[tuple[Location, int]], pending_text: str, recent,
           tz: str = "") -> str:
    pend = ""
    if pending_text:
        pend = (f'<div class="card">Waiting for a second scan after {escape(pending_text)}. '
                f'<form method="post" action="/pending/clear" style="display:inline">'
                f'<button>Cancel</button></form></div>')
    if not grids:
        grids = ['<div class="card">No printers yet. <a href="/settings">Add one in Settings</a>.</div>']
    locs = ""
    if locations:
        items = "".join(f'<li><a href="/locations/{escape(l.slug)}">{escape(l.name)}</a>'
                        f' <span class="dim">{n if n >= 0 else "?"} spool{"" if n == 1 else "s"}</span></li>'
                        for l, n in locations)
        locs = f'<h2>Storage</h2><div class="card"><ul class="plain">{items}</ul></div>'
    rows = "".join(
        f'<tr><td class="dim">{clock(ts, tz)}</td>'
        f'<td>{escape(action)}</td><td>{escape(target or "")}</td>'
        f'<td>{"#" + str(sid) if sid else ""} {escape(detail or "")}</td></tr>'
        for ts, sid, target, action, detail in recent)
    log = f'<h2>Recent</h2><div class="card"><table>{rows}</table></div>' if rows else ""
    return page("Spooltag", f'{pend}{"".join(grids)}{locs}{log}', refresh=30)


def qr_svg(url: str) -> str:
    return segno.make(url, error="m").svg_inline(scale=3, border=2, dark="#000", light="#fff")


def tag_card(url: str, title: str, sub: str = "", q: str = "", label: str = "", write: str = "") -> str:
    """`label`: path of this tag's printable label page (/label/...), shown as a Print label button.
    `write`: its tag path (/s/42), shown as a Write tag button for a paired computer."""
    qattr = f' data-q="{escape(q)}"' if q else ""
    lbl = (f' <a href="{escape(label)}" target="_blank" rel="noopener"><button type="button">Print label</button></a>'
           if label else "")
    if write:
        what = unescape(re.sub(r"<[^>]*>", "", title))
        lbl += (f' <button type="button" class="write" data-write="{escape(write)}" data-label="{escape(what)}">'
                f'Write tag</button>')
    return (f'<div class="card tag"{qattr}>{qr_svg(url)}<div><b>{title}</b>'
            f'{"<br><span class=dim>" + sub + "</span>" if sub else ""}<br><code>{escape(url)}</code>'
            f'<br><button class="copy" data-url="{escape(url)}">Copy URL</button>{lbl}</div></div>')


# A label: QR code on the left, text on the right (62x65: QR code above the text). Printed straight from
# the browser (Brother QL, Dymo, Zebra... installed as a normal printer); @page sets the paper size.
# CUPS turns a page that is wider than long by 90 degrees when the paper is longer than wide, as paper
# sizes for continuous tape usually are. 62x65 is longer than wide so that it is never turned.
LABEL_CSS = """
@page{size:%Wmm %Hmm;margin:0}
*{box-sizing:border-box}html,body{margin:0;background:#fff;color:#000}
.label{width:%Wmm;height:%Hmm;display:flex;align-items:center;gap:1.2mm;padding:1.2mm 1.6mm 1.2mm 1mm;
 font-family:system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;overflow:hidden;background:#fff}
.label .qr{width:27.5mm;height:27.5mm;flex:none}.label .qr svg{width:100%;height:100%;display:block}
.label .txt{min-width:0;flex:1;line-height:1.12}
.label .big{font-size:13pt;font-weight:800;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.label .ln{font-size:7.6pt;font-weight:600;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;
 overflow:hidden;margin-top:.5mm;overflow-wrap:anywhere}
.label .sw{display:inline-block;width:3.2mm;height:3.2mm;border-radius:50%;border:.25mm solid #000;
 margin-right:1mm;vertical-align:.1mm;-webkit-print-color-adjust:exact;print-color-adjust:exact}
.s62x30{gap:1.5mm;padding:1.2mm 3mm 1.2mm 2mm}.s62x30 .big{font-size:17pt}.s62x30 .ln{font-size:9.5pt}
.s62x65{flex-direction:column;justify-content:center;gap:0;padding:2mm 3mm}
.s62x65 .qr{width:38mm;height:38mm}.s62x65 .txt{flex:none;width:100%;text-align:center}
.s62x65 .big{font-size:20pt}.s62x65 .ln{font-size:11pt}.s62x65 .sw{width:4.5mm;height:4.5mm}
@media screen{body{background:#e9e9e9;padding:24px;font-family:system-ui,sans-serif}
 .sheet{transform:scale(2.4);transform-origin:top left;width:%Wmm;height:%Hmm;margin-bottom:calc(%Hmm * 1.4 + 24px);
  box-shadow:0 1px 4px rgba(0,0,0,.3)}
 .help{max-width:34em;font-size:14px;color:#333}.help button{font:inherit;padding:6px 12px}}
@media print{.help{display:none}.sheet{transform:none}}
"""


def label_page(url: str, big: str, lines: list[str], color_hex: Optional[str] = None,
               size: str = "50x30") -> str:
    """Printable label. `big` and `lines` are plain text (escaped here). `size`: a key of LABEL_SIZES."""
    width, height = size.split("x")
    css = LABEL_CSS.replace("%W", width).replace("%H", height)
    paper = (f'{width} × {height} mm labels' if size == "50x30" else
             f'a paper size 62 mm wide and {height} mm long' + (' or longer' if size == "62x65" else ''))
    dot = (f'<span class="sw" style="background:#{escape(color_hex[:6])}"></span>'
           if color_hex and all(c in "0123456789abcdefABCDEF" for c in color_hex[:6]) and len(color_hex) >= 6 else "")
    text = "".join(f'<div class="ln">{escape(l)}</div>' for l in lines if l)
    qr = segno.make(url, error="m").svg_inline(border=2, dark="#000", light="#fff", omitsize=True)
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Label: {escape(big)}</title>'
            f'{ICON_LINKS}<style>{css}</style><script src="{APP_JS_URL}" defer></script></head>'
            f'<body data-autoprint="1"><div class="sheet"><div class="label s{size}"><div class="qr">{qr}</div>'
            f'<div class="txt"><div class="big">{dot}{escape(big)}</div>{text}</div></div></div>'
            f'<div class="help"><p><button class="print-now">Print</button></p>'
            f'<p>In the print dialog pick your label printer and {paper}, with margins <b>None</b> '
            f'and scale <b>100%</b> (Chrome: More settings). The QR code opens <code>{escape(url)}</code>, '
            f'the same address as the NFC tag.</p></div></body></html>')


def tags(base: str, printers: list[Printer], locations: list[Location], spools: list[dict],
         error: Optional[str], writer_box: str = "", script: str = "") -> str:
    """`writer_box`: the "Write tags with" box when a computer is paired; every tag then gets a Write button."""
    on = '<select id="writer"' in writer_box
    parts = ['<h1>Tag URLs</h1><div class="card"><b>Writing a tag</b><ol style="margin:.4em 0 0;padding-left:1.3em">'
             '<li>Tap <b>Copy URL</b> (on the phone), or scan the QR code with the phone\'s camera and copy the link.</li>'
             '<li>In NFC Tools: <b>Write → Add a record → Custom URL</b>, paste, OK.</li>'
             '<li>Tap <b>Write</b> and hold the phone to the tag.</li></ol>'
             '<p class="dim" style="margin:.5em 0 0">Tool and storage tags are written once; spool tags '
             'whenever a box gets a new spool.</p></div>', writer_box]
    for p in printers:
        cards = "".join(tag_card(f"{base}/t/{p.slug}/{t}", f"{escape(p.name)} {escape(p.tool_label(t))}",
                                 label=f"/label/t/{p.slug}/{t}", write=f"/t/{p.slug}/{t}" if on else "")
                        for t in p.tool_numbers())
        what = "AMS slot" if p.is_ams else "tool"
        parts.append(f'<h2>{escape(p.name)}</h2><details open><summary>{p.num_tools} {what} tag'
                     f'{"" if p.num_tools == 1 else "s"}</summary>{cards}</details>')
    if locations:
        cards = "".join(tag_card(f"{base}/l/{l.slug}", escape(l.name), label=f"/label/l/{l.slug}",
                                 write=f"/l/{l.slug}" if on else "")
                        for l in locations)
        parts.append(f'<h2>Storage</h2>{cards}')
    spool_cards = "".join(
        tag_card(f"{base}/s/{s['id']}",
                  f'{swatch((s.get("filament") or {}).get("color_hex"))}#{s["id"]} {escape(spool_label(s))}',
                  escape(s.get("location") or ""),
                  (spool_label(s) + " " + str(s["id"]) + " " + (s.get("location") or "")).lower(),
                  label=f"/label/s/{s['id']}", write=f"/s/{s['id']}" if on else "")
        for s in sorted(spools, key=lambda s: s["id"]))
    err = f'<div class="card bad">{escape(error)}</div>' if error else ""
    parts.append(f'<h2>Spools</h2>{err}<input id="q" placeholder="Filter spools…">{spool_cards}')
    return page("Tags", "".join(parts), script=script if on else "")


def general_form(s: Settings) -> str:
    chk = " checked" if s.allow_public_urls else ""
    sizes = "".join(f'<option value="{k}"{" selected" if k == s.label_size else ""}>{escape(v)}</option>'
                    for k, v in LABEL_SIZES.items())
    return (f'<div class="card"><form method="post" action="/settings/general">'
            f'<label>Spoolman URL</label><input name="spoolman_url" required value="{escape(s.spoolman_url)}"'
            f' placeholder="http://10.10.2.176:7912">'
            f'<label>Tag base URL — written onto every tag, so changing it breaks the tags already written'
            f' (empty = this page\'s address)</label>'
            f'<input name="base_url" value="{escape(s.base_url)}" placeholder="http://10.10.2.176:7913">'
            f'<div class="grid2"><div><label>Spoolman location for a tool ({{printer}}, {{tool}})</label>'
            f'<input name="location_format" required value="{escape(s.location_format)}"'
            f' placeholder="{{printer}} T{{tool}}"></div>'
            f'<div><label>Location for a replaced or cleared spool (empty = leave it)</label>'
            f'<input name="unload_location" value="{escape(s.unload_location)}" placeholder="Dry rack"></div>'
            f'<div><label>Seconds to wait for the second scan</label><input name="pending_timeout" type="number"'
            f' min="10" max="3600" required value="{s.pending_timeout}"></div>'
            f'<div><label>Time zone for the scan log (empty = server time)</label>'
            f'<input name="timezone" value="{escape(s.timezone)}" placeholder="America/Denver"></div></div>'
            f'<label>Label size (Print label buttons)</label><select name="label_size">{sizes}</select>'
            f'<label>Other host names this page is opened by (IP addresses and the tag base URL\'s host'
            f' always work)</label>'
            f'<input name="extra_hosts" value="{escape(s.extra_hosts)}" placeholder="spooltag.lan">'
            f'<label class="check"><input type="checkbox" name="allow_public_urls"{chk}>'
            f'Allow service URLs on public internet addresses (normally off: Spoolman, Moonraker and '
            f'Bambuddy are on your network)</label>'
            f'<p class="dim" style="margin:.5em 0 0">A new location format applies to the next scan; '
            f'spools already loaded keep their old location text until they are scanned again.</p>'
            f'<div style="margin-top:10px"><button class="primary">Save</button></div></form></div>')


def admin_section(has_password: bool) -> str:
    pw = ('<label>New password (8+ characters)</label><input name="new" type="password" required minlength="8"'
          ' autocomplete="new-password"><label>New password again</label>'
          '<input name="confirm" type="password" required minlength="8" autocomplete="new-password">')
    if not has_password:
        return ('<h2>Admin password</h2><div class="card"><p class="bad" style="margin-top:0">No admin password: '
                'anyone on your network can change these settings. Tag scanning never needs a password.</p>'
                f'<form method="post" action="/settings/password"><input type="hidden" name="action" value="set">'
                f'{pw}<div style="margin-top:10px"><button class="primary">Set password</button></div></form></div>')
    current = ('<label>Current password</label><input name="current" type="password" required'
               ' autocomplete="current-password">')
    return ('<h2>Admin password</h2><div class="card"><p class="dim" style="margin-top:0">Settings and the '
            'Clear buttons need the password. Tag scanning doesn\'t.</p>'
            '<form method="post" action="/logout"><button>Log out</button></form>'
            '<details><summary>Change password</summary><form method="post" action="/settings/password">'
            f'<input type="hidden" name="action" value="set">{current}{pw}'
            '<div style="margin-top:10px"><button class="primary">Change password</button></div></form></details>'
            '<details><summary>Remove password</summary><form method="post" action="/settings/password" '
            'data-confirm="Remove the admin password? Anyone on your network will be able to change settings.">'
            f'<input type="hidden" name="action" value="remove">{current}'
            '<div style="margin-top:10px"><button class="danger">Remove password</button></div></form></details>'
            '</div>')


def backup_section() -> str:
    return ('<h2>Backup &amp; restore</h2><div class="card">'
            '<p class="bad" style="margin-top:0"><b>A backup contains your API keys and the admin password '
            'hash.</b> Store it somewhere private, like a password file.</p>'
            '<p class="dim">It holds spooltag\'s own settings, printers, storage locations and scan log - not '
            'Spoolman, Moonraker, Bambuddy or anything on the printers.</p>'
            '<form method="post" action="/settings/backup"><button class="primary">Download backup</button></form>'
            '<h3>Restore</h3>'
            '<form method="post" action="/settings/restore" enctype="multipart/form-data" '
            'data-confirm="Replace ALL spooltag configuration with this backup? A safety copy of the current '
            'configuration is saved first.">'
            '<input type="file" name="backup" required accept=".db,.sqlite,.sqlite3,application/vnd.sqlite3,'
            'application/x-sqlite3">'
            '<label class="check"><input type="checkbox" name="confirm_replace" required>'
            'Replace all spooltag configuration (settings, printers, locations, admin password) with the '
            'backup</label>'
            '<div style="margin-top:10px"><button class="danger">Restore backup</button></div></form>'
            '<p class="dim">Before restoring, the current configuration is saved in the data folder under '
            '<code>backups/</code> (the last 5 are kept). Everyone is logged out and pending scans are '
            'cancelled. Printer and location ids and the tag base URL come from the backup, so tags written '
            'for it keep working.</p></div>')


def settings(general: Settings, printers: list[Printer], locations: list[Location], notice: str = "",
             error: str = "", has_password: bool = False, writers: str = "", script: str = "") -> str:
    msg = (f'<div class="card bad">{escape(error)}</div>' if error else
           f'<div class="card ok">{escape(notice)}</div>' if notice else "")

    def printer_form(p: Optional[Printer]) -> str:
        new = p is None
        p = p or Printer("", "", "", "", 1, False, False)
        slug_field = ('<label>Short id for tag URLs (optional)</label>'
                      '<input name="slug" placeholder="made from the name, e.g. v0" pattern="[a-z0-9][a-z0-9-]*">'
                      if new else f'<input type="hidden" name="slug" value="{escape(p.slug)}">'
                      '<input type="hidden" name="mode" value="edit">')
        chk = lambda on: " checked" if on else ""  # noqa: E731
        sel = lambda k: " selected" if p.kind == k else ""  # noqa: E731
        # The key is never sent back to the browser: blank keeps the stored one.
        key_note = "a key is saved; leave blank to keep it" if p.api_key else "none saved"
        clear_key = ('<label class="check"><input type="checkbox" name="clear_api_key">Remove the saved key</label>'
                     if p.api_key else "")
        return (f'<form method="post" action="/settings/printers">'
                f'<label>Type</label><select name="kind">'
                f'<option value="{KLIPPER}"{sel(KLIPPER)}>Klipper printer (Moonraker)</option>'
                f'<option value="{BAMBUDDY}"{sel(BAMBUDDY)}>Bambu AMS (via Bambuddy, Spoolman mode)</option></select>'
                f'<div class="grid2"><div><label>Name</label><input name="name" required value="{escape(p.name)}"'
                f' placeholder="Voron V0"></div><div><label>Tools / AMS slots</label><input name="num_tools"'
                f' type="number" min="1" max="32" required value="{p.num_tools}"></div></div>'
                f'<label>Moonraker URL, or Bambuddy URL for an AMS</label><input name="moonraker_url" required'
                f' value="{escape(p.moonraker_url)}" placeholder="http://10.10.2.50:7125">'
                f'<label>API key (Moonraker: only if this server isn\'t a trusted client; '
                f'Bambuddy: a key with Read status + Manage inventory)</label>'
                f'<input name="api_key" type="password" autocomplete="off" value="" placeholder="{key_note}">'
                f'{clear_key}'
                f'<label>Printer id in Bambuddy (AMS only)</label><input name="remote_id" inputmode="numeric"'
                f' value="{p.remote_id or ""}" placeholder="1">{slug_field}'
                f'<label class="check"><input type="checkbox" name="save_variables"{chk(p.save_variables)}>'
                f'SAVE_VARIABLE t&lt;n&gt;__spool_id (Klipper only; needs [save_variables])</label>'
                f'<label class="check"><input type="checkbox" name="macro_variable"{chk(p.macro_variable)}>'
                f'SET_GCODE_VARIABLE on T&lt;n&gt; macros (Klipper only; needs variable_spool_id)</label>'
                f'<label class="check"><input type="checkbox" name="indx_spool"{chk(p.indx_spool)}>'
                f'INDX_SET_SPOOL TOOL=&lt;n&gt; (Bondtech INDX: the tool\'s Spool ID, for Preflight and '
                f'spool_sync)</label>'
                f'<label class="check"><input type="checkbox" name="follow_ams"{chk(p.follow_ams)}>'
                f'Follow Bambuddy (AMS only): when Bambuddy puts a spool in a slot or takes it out by itself, '
                f'as it does for Bambu spools with RFID, update its Spoolman location</label>'
                f'<div style="margin-top:10px"><button class="primary">{"Add printer" if new else "Save"}</button></div>'
                f'</form>')

    plist = "".join(
        f'<div class="card"><div class="row"><div><b>{escape(p.name)}</b> <span class="dim">'
        f'{p.num_tools} {"AMS slot" if p.is_ams else "tool"}{"" if p.num_tools == 1 else "s"}'
        f'{" via Bambuddy" if p.is_ams else ""} · tags /t/{escape(p.slug)}/&lt;n&gt;</span></div>'
        f'<form method="post" action="/settings/printers/{escape(p.slug)}/delete" '
        f'data-confirm="{escape("Remove " + p.name + "? Its tool tags stop working.")}">'
        f'<button class="danger">Remove</button></form></div>'
        f'<details><summary>Edit</summary>{printer_form(p)}</details></div>'
        for p in printers)
    llist = "".join(
        f'<li class="row"><span>{escape(l.name)} <span class="dim">/l/{escape(l.slug)}</span></span>'
        f'<form method="post" action="/settings/locations/{escape(l.slug)}/delete" '
        f'data-confirm="{escape("Remove " + l.name + "? Its tag stops working.")}">'
        f'<button class="danger">Remove</button></form></li>'
        for l in locations)
    return page("Settings", f'<h1>Settings</h1>{msg}'
                f'<h2>General</h2>{general_form(general)}'
                f'<h2>Printers</h2>{plist}<div class="card"><h3>Add a printer</h3>{printer_form(None)}</div>'
                f'<h2>Storage locations</h2>'
                f'<p class="dim">The name is written to Spoolman as the spool\'s location, exactly as typed.</p>'
                f'{"<div class=card><ul class=plain>" + llist + "</ul></div>" if llist else ""}'
                f'<div class="card"><h3>Add a location</h3><form method="post" action="/settings/locations">'
                f'<label>Name</label><input name="name" required maxlength="100" placeholder="Dry box 1">'
                f'<label>Short id for the tag URL (optional)</label>'
                f'<input name="slug" placeholder="made from the name, e.g. dry-box-1" pattern="[a-z0-9][a-z0-9-]*">'
                f'<div style="margin-top:10px"><button class="primary">Add location</button></div></form></div>'
                f'<p class="dim">Short ids are fixed once created because they\'re written onto tags. '
                f'To change one, remove it, add it again and rewrite the tag.</p>'
                f'{writers}{admin_section(has_password)}{backup_section()}', script=script)


def confirm_scan(what: str, action: str) -> str:
    """Shown instead of acting when the browser can't tell a tag tap from a link on another website."""
    return page("Confirm scan", f'<h1>Confirm this scan?</h1><div class="card">'
                f'<p style="margin-top:0">Your browser reports this as a link from outside spooltag. Newer Android '
                f'phones say that for every tag tap. Nothing has been changed yet.</p><div class="big">{escape(what)}</div>'
                f'<form method="post" action="{escape(action)}" style="margin-top:10px">'
                f'<button class="primary" formaction="{escape(action)}?trust=1">Scan, and don\'t ask again on this '
                f'phone</button> <button>Scan just this once</button></form>'
                f'<p class="dim">If you didn\'t mean to scan anything, just close this page.</p></div>')


def login(next_path: str, error: str = "") -> str:
    err = f'<div class="card bad">{escape(error)}</div>' if error else ""
    return page("Log in", f'<h1>Admin login</h1>{err}<div class="card">'
                f'<form method="post" action="/login"><input type="hidden" name="next" value="{escape(next_path)}">'
                f'<label>Password</label><input name="password" type="password" required autofocus'
                f' autocomplete="current-password"><div style="margin-top:10px">'
                f'<button class="primary">Log in</button></div></form>'
                f'<p class="dim">Tag scanning works without logging in. Forgot the password? Run '
                f'<code>docker exec spooltag python -m app.admin reset-password</code> on the Docker host.</p>'
                f'</div>')
