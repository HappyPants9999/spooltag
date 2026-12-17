"""Intake: add spools to Spoolman and record BTT TD-1 / TD1S readings (TD and colour).

The TD-1 is read in the browser with Web Serial (Chrome or Edge on a computer, over HTTPS or
localhost). Everything that touches Spoolman goes through spooltag's server, so Spoolman needs
no CORS setup and the browser talks only to spooltag.

  GET  /intake                         the page (admin)
  GET  /intake/added?ids=12,13         result: the new spools' tag URLs and QR codes (admin)
  GET  /intake/api/catalog             vendors, filaments, spools, locations, materials (admin)
  GET  /intake/api/spoolmandb?q=...    search SpoolmanDB through Spoolman (admin)
  POST /intake/api/td-field            create the "td" filament field in Spoolman (admin)
  POST /intake/api/spools              add spool(s), creating the vendor/filament if new (admin)
  POST /intake/api/filaments/{id}/measure   save TD and/or colour on a filament (admin)

TD is stored on the *filament* (a product in one colour), in a Spoolman extra field "td"
(type float, unit mm). Spoolman stores extra-field values JSON-encoded: 1.6 is sent as "1.6".

The TD-1 line format (115200 baud; the last two CSV fields are TD and a hex colour) follows
Digicrat/td1_browser (MIT licence, https://github.com/Digicrat/td1_browser).
"""
import json
import re
from html import escape
from typing import Any, Callable, Optional

import httpx
from fastapi import FastAPI, Path, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field, field_validator

from . import pages
from .clients import Spoolman, SpoolmanError, spool_label

TD_KEY = "td"
TD_FIELD = {"name": "TD", "field_type": "float", "unit": "mm", "order": 900}
HEX_RE = re.compile(r"^[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$")
MAX_ROLLS = 20
MAX_ID = 2_147_483_647

# Fallback densities (g/cm³) when SpoolmanDB's material list isn't available.
DENSITIES = {"PLA": 1.24, "PLA+": 1.24, "PETG": 1.27, "ABS": 1.04, "ASA": 1.07, "TPU": 1.21, "PC": 1.20,
             "PA": 1.14, "PA-CF": 1.10, "PET-CF": 1.30, "PLA-CF": 1.20, "PETG-CF": 1.25, "PVA": 1.23,
             "HIPS": 1.04, "PP": 0.90}


def _hex(v: Optional[str]) -> Optional[str]:
    if v is None or v == "":
        return None
    v = v.strip().lstrip("#")
    if not HEX_RE.match(v):
        raise ValueError("colour must be a hex code like 1E88E5")
    return v.upper()


def _text(v: Optional[str], limit: int) -> Optional[str]:
    if v is None:
        return None
    v = " ".join(v.split())
    if any(ord(c) < 0x20 for c in v):
        raise ValueError("control characters aren't allowed")
    if len(v) > limit:
        raise ValueError(f"at most {limit} characters")
    return v or None


class NewFilament(BaseModel):
    name: str
    material: str
    color_hex: Optional[str] = None
    density: float = Field(gt=0, le=10)
    diameter: float = Field(1.75, gt=0, le=10)
    weight: Optional[float] = Field(None, gt=0, le=100_000)
    spool_weight: Optional[float] = Field(None, ge=0, le=100_000)
    extruder_temp: Optional[int] = Field(None, ge=0, le=600)
    bed_temp: Optional[int] = Field(None, ge=0, le=300)
    external_id: Optional[str] = None

    @field_validator("name", "material")
    @classmethod
    def _required(cls, v: str) -> str:
        v = _text(v, 64)
        if not v:
            raise ValueError("required")
        return v

    @field_validator("external_id")
    @classmethod
    def _ext(cls, v: Optional[str]) -> Optional[str]:
        return _text(v, 256)

    @field_validator("color_hex")
    @classmethod
    def check_color(cls, v: Optional[str]) -> Optional[str]:
        return _hex(v)


class AddSpools(BaseModel):
    vendor_id: Optional[int] = Field(None, ge=1, le=MAX_ID)
    vendor_name: Optional[str] = None
    filament_id: Optional[int] = Field(None, ge=1, le=MAX_ID)
    filament: Optional[NewFilament] = None
    td: Optional[float] = Field(None, gt=0, le=100)
    update_td: bool = False
    remaining_weight: Optional[float] = Field(None, ge=0, le=100_000)
    location: Optional[str] = None
    lot_nr: Optional[str] = None
    comment: Optional[str] = None
    count: int = Field(1, ge=1, le=MAX_ROLLS)

    @field_validator("vendor_name")
    @classmethod
    def _vendor(cls, v: Optional[str]) -> Optional[str]:
        return _text(v, 64)

    @field_validator("location", "lot_nr")
    @classmethod
    def _short(cls, v: Optional[str]) -> Optional[str]:
        return _text(v, 64)

    @field_validator("comment")
    @classmethod
    def _comment(cls, v: Optional[str]) -> Optional[str]:
        return _text(v, 1024)


class Measure(BaseModel):
    td: Optional[float] = Field(None, gt=0, le=100)
    color_hex: Optional[str] = None

    @field_validator("color_hex")
    @classmethod
    def check_color(cls, v: Optional[str]) -> Optional[str]:
        return _hex(v)


def td_value(entity: dict) -> Optional[float]:
    raw = (entity.get("extra") or {}).get(TD_KEY)
    if raw in (None, ""):
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        value = raw
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def td_extra(td: float) -> dict:
    return {TD_KEY: json.dumps(round(td, 2))}


def _filament_row(f: dict, spool_counts: dict[int, int]) -> dict:
    return {"id": f["id"], "vendor_id": (f.get("vendor") or {}).get("id"), "name": f.get("name") or "",
            "material": f.get("material") or "", "color_hex": f.get("color_hex") or
            (f.get("multi_color_hexes") or "").split(",")[0] or None,
            "td": td_value(f), "density": f.get("density"), "diameter": f.get("diameter"),
            "weight": f.get("weight"), "spool_weight": f.get("spool_weight"),
            "extruder_temp": f.get("settings_extruder_temp"), "bed_temp": f.get("settings_bed_temp"),
            "spools": spool_counts.get(f["id"], 0)}


def _spool_row(s: dict) -> dict:
    fil = s.get("filament") or {}
    return {"id": s["id"], "filament_id": fil.get("id"), "label": spool_label(s),
            "location": s.get("location") or "", "remaining": s.get("remaining_weight"),
            "color_hex": fil.get("color_hex"), "td": td_value(fil)}


def _external_row(f: dict) -> dict:
    return {k: f.get(k) for k in ("id", "manufacturer", "name", "material", "density", "weight",
                                  "spool_weight", "diameter", "color_hex", "extruder_temp", "bed_temp")}


def _error(text: str, code: int = 400) -> JSONResponse:
    return JSONResponse({"error": text}, code)


def _upstream(e: Exception) -> JSONResponse:
    if isinstance(e, SpoolmanError):
        return _error(f"Spoolman refused it: {e.message}", 502)
    return _error(f"Spoolman unreachable ({type(e).__name__})", 502)


def register(app: FastAPI, spoolman_of: Callable[[Request], Spoolman], store_of: Callable[[Request], Any],
             base_of: Callable[[Request], str], admin: list,
             writer_box: Callable[[Request, str], tuple[str, str]]) -> None:
    """Add the intake routes. `admin` is main.py's admin dependency list, `writer_box` its "Write tags
    with" box (empty without a paired computer)."""

    @app.get("/static/intake.js")
    async def intake_js():
        return Response(INTAKE_JS, media_type="text/javascript", headers={"Cache-Control": "max-age=86400"})

    @app.get("/intake", response_class=HTMLResponse, dependencies=admin)
    async def intake_page():
        return HTMLResponse(page())

    @app.get("/intake/added", response_class=HTMLResponse, dependencies=admin)
    async def added(request: Request, ids: str = Query("", max_length=300)):
        wanted = [int(x) for x in ids.split(",") if re.fullmatch(r"[0-9]{1,10}", x)][:MAX_ROLLS]
        spoolman = spoolman_of(request)
        spools, error = [], ""
        try:
            for sid in wanted:
                if (s := await spoolman.spool(sid)) is not None:
                    spools.append(s)
        except httpx.HTTPError as e:
            error = f"Spoolman unreachable ({type(e).__name__})"
        return HTMLResponse(added_page(base_of(request), spools, error, *writer_box(
            request, "Write all these tags" if len(spools) > 1 else "")))

    @app.get("/intake/api/catalog", dependencies=admin)
    async def catalog(request: Request):
        spoolman = spoolman_of(request)
        try:
            vendors = await spoolman.vendors()
            filaments = await spoolman.filaments()
            spools = await spoolman.spools()
            fields = await spoolman.fields("filament")
        except (httpx.HTTPError, SpoolmanError) as e:
            return _upstream(e)
        try:
            materials = [{"material": m.get("material"), "density": m.get("density"),
                          "extruder_temp": m.get("extruder_temp"), "bed_temp": m.get("bed_temp")}
                         for m in await spoolman.external_materials() if m.get("material")]
        except (httpx.HTTPError, SpoolmanError, AttributeError):
            materials = []
        known = {m["material"].upper() for m in materials}
        materials += [{"material": k, "density": v} for k, v in DENSITIES.items() if k not in known]
        counts: dict[int, int] = {}
        for s in spools:
            fid = (s.get("filament") or {}).get("id")
            if fid is not None:
                counts[fid] = counts.get(fid, 0) + 1
        return {
            "td_field": any(f.get("key") == TD_KEY for f in fields),
            "vendors": sorted(({"id": v["id"], "name": v.get("name") or f"Vendor {v['id']}"} for v in vendors),
                              key=lambda v: v["name"].casefold()),
            "filaments": [_filament_row(f, counts) for f in filaments],
            "spools": sorted((_spool_row(s) for s in spools), key=lambda s: s["id"]),
            "locations": [l.name for l in store_of(request).locations()],
            "materials": sorted(materials, key=lambda m: m["material"]),
        }

    @app.get("/intake/api/spoolmandb", dependencies=admin)
    async def spoolmandb(request: Request, q: str = Query(..., min_length=2, max_length=100)):
        try:
            hits = await spoolman_of(request).search_external(" ".join(q.split()), 40)
        except (httpx.HTTPError, SpoolmanError) as e:
            return _upstream(e)
        return [_external_row(f) for f in hits if isinstance(f, dict)]

    @app.post("/intake/api/td-field", dependencies=admin)
    async def create_td_field(request: Request):
        spoolman = spoolman_of(request)
        try:
            if not any(f.get("key") == TD_KEY for f in await spoolman.fields("filament")):
                await spoolman.create_field("filament", TD_KEY, TD_FIELD)
        except (httpx.HTTPError, SpoolmanError) as e:
            return _upstream(e)
        return {"ok": True}

    @app.post("/intake/api/spools", dependencies=admin)
    async def add_spools(request: Request, body: AddSpools):
        if (body.filament_id is None) == (body.filament is None):
            return _error("Pick an existing filament or describe a new one.")
        spoolman = spoolman_of(request)
        try:
            if body.filament_id is not None:
                filament = await spoolman.filament(body.filament_id)
                if body.update_td and body.td is not None:
                    filament = await spoolman.update_filament(filament["id"], {"extra": td_extra(body.td)})
            else:
                vendor_id = body.vendor_id
                if vendor_id is None and body.vendor_name:
                    existing = [v for v in await spoolman.vendors()
                                if (v.get("name") or "").casefold() == body.vendor_name.casefold()]
                    vendor_id = existing[0]["id"] if existing else (await spoolman.create_vendor(body.vendor_name))["id"]
                if vendor_id is None:
                    return _error("Pick a vendor or type a new vendor name.")
                f = body.filament
                data = {"name": f.name, "vendor_id": vendor_id, "material": f.material, "density": f.density,
                        "diameter": f.diameter, "weight": f.weight, "spool_weight": f.spool_weight,
                        "settings_extruder_temp": f.extruder_temp, "settings_bed_temp": f.bed_temp,
                        "color_hex": f.color_hex, "external_id": f.external_id}
                if body.td is not None:
                    data["extra"] = td_extra(body.td)
                filament = await spoolman.create_filament({k: v for k, v in data.items() if v is not None})
            spool = {"filament_id": filament["id"], "location": body.location, "lot_nr": body.lot_nr,
                     "comment": body.comment}
            remaining = body.remaining_weight if body.remaining_weight is not None else filament.get("weight")
            if remaining is not None:
                spool["remaining_weight"] = remaining
            ids = [(await spoolman.create_spool({k: v for k, v in spool.items() if v is not None}))["id"]
                   for _ in range(body.count)]
        except (httpx.HTTPError, SpoolmanError) as e:
            return _upstream(e)
        return {"filament_id": filament["id"], "spool_ids": ids,
                "next": "/intake/added?ids=" + ",".join(str(i) for i in ids)}

    @app.post("/intake/api/filaments/{filament_id}/measure", dependencies=admin)
    async def measure(request: Request, body: Measure, filament_id: int = Path(ge=1, le=MAX_ID)):
        data: dict[str, Any] = {}
        if body.td is not None:
            data["extra"] = td_extra(body.td)
        if body.color_hex is not None:
            data["color_hex"] = body.color_hex
        if not data:
            return _error("Nothing to save: tick TD and/or colour.")
        try:
            f = await spoolman_of(request).update_filament(filament_id, data)
        except (httpx.HTTPError, SpoolmanError) as e:
            return _upstream(e)
        return {"ok": True, "filament": _filament_row(f, {})}


# Pages ---------------------------------------------------------------------------------

def page() -> str:
    body = """<h1>Add &amp; measure spools</h1>
<div class="card" id="td1">
 <div class="row"><b>BTT TD-1 / TD1S</b><span id="td1-status" class="dim">Not connected</span></div>
 <p id="td1-unsupported" class="bad" hidden>This browser can't reach USB serial devices. Use Chrome or Edge on a
 computer (not a phone), with spooltag opened over https or on localhost. You can still type TD and colour below.</p>
 <div class="row" style="margin-top:8px"><div><button id="td1-connect" class="primary">Connect TD-1</button>
 <button id="td1-disconnect" hidden>Disconnect</button></div>
 <label class="check" style="margin:0"><input type="checkbox" id="td1-hold">Hold this reading</label></div>
 <div class="grid2"><div><label for="m-td">TD (mm)</label><input id="m-td" type="number" step="0.1" min="0.1" max="100"
 placeholder="from the TD-1"></div><div><label for="m-hex">Colour</label><div class="row">
 <input id="m-color" type="color" value="#808080" style="width:3.2em;padding:2px">
 <input id="m-hex" placeholder="1E88E5" maxlength="7"></div></div></div>
 <details><summary>TD-1 raw output</summary><pre id="td1-log" class="log"></pre></details>
</div>
<div class="card bad" id="td-missing" hidden>Spoolman has no <b>td</b> filament field yet, so TD readings can't be saved.
 <button id="td-create" class="primary">Create it (Float, mm)</button></div>
<p id="load-error" class="card bad" hidden></p>
<div class="tabs"><button data-tab="add" class="primary">Add spool</button><button data-tab="update">Update existing spool</button></div>

<section id="tab-add">
 <div class="card">
  <h3>1. Vendor</h3>
  <select id="vendor"></select>
  <input id="vendor-new" placeholder="New vendor name, e.g. VOXELPLA" maxlength="64" hidden>
  <h3>2. Filament</h3>
  <div id="fil-suggest"></div>
  <select id="filament"></select>
  <div id="fil-existing" class="dim" hidden></div>
  <label class="check" id="fil-update-td-row" hidden><input type="checkbox" id="fil-update-td" checked>
   Save this TD reading on the filament</label>
  <div id="fil-new" hidden>
   <label for="db-q">Look it up in SpoolmanDB (optional)</label>
   <input id="db-q" placeholder="e.g. bambu pla basic jade white" maxlength="100">
   <div id="db-results" class="dbres"></div>
   <div id="db-picked" class="dim" hidden></div>
   <div class="grid2">
    <div><label for="f-name">Name *</label><input id="f-name" maxlength="64" placeholder="PLA Basic Jade White"></div>
    <div><label for="f-material">Material *</label><input id="f-material" list="materials" maxlength="64" placeholder="PLA"></div>
    <div><label for="f-density">Density g/cm³ *</label><input id="f-density" type="number" step="0.01" min="0.1" max="10"></div>
    <div><label for="f-diameter">Diameter mm</label><input id="f-diameter" type="number" step="0.01" value="1.75"></div>
    <div><label for="f-weight">Net weight g</label><input id="f-weight" type="number" step="1" value="1000"></div>
    <div><label for="f-spool-weight">Empty spool weight g</label><input id="f-spool-weight" type="number" step="1"></div>
    <div><label for="f-nozzle">Nozzle °C</label><input id="f-nozzle" type="number" step="1"></div>
    <div><label for="f-bed">Bed °C</label><input id="f-bed" type="number" step="1"></div>
   </div>
   <p class="dim" style="margin:.4em 0 0">Colour and TD come from the TD-1 panel above.
   <button id="use-db-color" hidden>Use the catalogue colour instead</button></p>
   <datalist id="materials"></datalist>
  </div>
  <h3>3. Spool</h3>
  <div class="grid2">
   <div><label for="s-remaining">Remaining g (empty = full)</label><input id="s-remaining" type="number" step="1" min="0"></div>
   <div><label for="s-count">Rolls of this</label><input id="s-count" type="number" min="1" max="20" value="1"></div>
   <div><label for="s-location">Location</label><select id="s-location"></select></div>
   <div><label for="s-lot">Lot number</label><input id="s-lot" maxlength="64"></div>
  </div>
  <label for="s-comment">Comment</label><input id="s-comment" maxlength="1024">
  <div class="row" style="margin-top:12px"><button id="add-spool" class="primary">Add spool</button>
   <span id="add-msg"></span></div>
 </div>
</section>

<section id="tab-update" hidden>
 <input id="spool-q" placeholder="Search spools: id, vendor, material, colour name, location…">
 <div id="upd-panel" class="card" hidden>
  <div class="dim" id="upd-title"></div>
  <table><tr><td></td><td>In Spoolman</td><td>Measured</td><td>Save</td></tr>
   <tr><td>TD</td><td id="upd-cur-td"></td><td id="upd-new-td"></td><td><input type="checkbox" id="upd-td" checked></td></tr>
   <tr><td>Colour</td><td id="upd-cur-hex"></td><td id="upd-new-hex"></td><td><input type="checkbox" id="upd-hex"></td></tr>
  </table>
  <p id="upd-shared" class="bad" hidden></p>
  <div class="row" style="margin-top:10px"><button id="upd-apply" class="primary">Save to filament</button>
   <span id="upd-msg"></span></div>
 </div>
 <div id="spool-list"></div>
</section>"""
    return pages.page("Add spools", body, script=pages.versioned("/static/intake.js", INTAKE_JS))


def added_page(base: str, spools: list[dict], error: str, box: str = "", script: str = "") -> str:
    if error:
        return pages.message("Spools added", f"The spools were added, but listing them failed: {error}")
    cards = "".join(
        pages.tag_card(f"{base}/s/{s['id']}",
                       f'{pages.swatch((s.get("filament") or {}).get("color_hex"))}#{s["id"]} {escape(spool_label(s))}',
                       escape(s.get("location") or ""), label=f"/label/s/{s['id']}",
                       write=f"/s/{s['id']}" if box else "")
        for s in spools)
    fid = (spools[0].get("filament") or {}).get("id") if spools else None
    again = (f'<a href="/intake?filament={fid}"><button class="primary">Add another roll of this filament</button></a> '
             if fid else "")
    n = len(spools)
    return pages.page("Spools added",
                      f'<h1 class="ok">✓ {n} spool{"" if n == 1 else "s"} added</h1>'
                      f'<div class="card">Write each spool\'s tag now: tap <b>Copy URL</b> on the phone, or scan '
                      f'the QR code, then write it with NFC Tools (Custom URL).</div>{box}{cards}'
                      f'<div class="row" style="margin-top:12px;justify-content:flex-start">{again}'
                      f'<a href="/intake"><button>Add a different spool</button></a></div>', script=script)


# The intake page's script (CSP: no inline script, so it is served as /static/intake.js).
# Names from Spoolman are only ever placed with textContent, never as HTML.
INTAKE_JS = r"""
(()=>{
const $=id=>document.getElementById(id);
const el=(tag,props={},...kids)=>{const e=document.createElement(tag);Object.assign(e,props);
 for(const k of kids)if(k!=null)e.append(k);return e};
const swatch=hex=>{const s=el('span',{className:'sw'});if(hex)s.style.background='#'+hex;return s};
let cat=null, reading={td:null,hex:null}, dbPick=null, picked=null;

async function api(path,opts={}){
 const r=await fetch(path,Object.assign({headers:{'Content-Type':'application/json'},credentials:'same-origin'},opts));
 const ct=r.headers.get('content-type')||'';
 if(!ct.includes('json'))throw new Error(r.redirected?'Your login expired: reload the page and log in.':'HTTP '+r.status);
 const body=await r.json();
 if(!r.ok){const d=body.error||body.detail;throw new Error(Array.isArray(d)?d.map(x=>(x.loc||[]).slice(-1)+': '+x.msg).join('; '):d||'HTTP '+r.status)}
 return body}
const msg=(id,text,ok)=>{const m=$(id);m.textContent=text;m.className=ok?'ok':'bad'};

// ---- measurement (TD-1 or typed) ----
function setReading(td,hex,fromDevice){
 if(fromDevice&&$('td1-hold').checked)return;
 if(td!=null){$('m-td').value=td}
 if(hex){$('m-hex').value=hex;$('m-color').value='#'+hex.slice(0,6)}
 readMeasure();}
function readMeasure(){
 const td=parseFloat($('m-td').value);reading.td=isFinite(td)&&td>0?td:null;
 const h=$('m-hex').value.trim().replace(/^#/,'').toUpperCase();reading.hex=/^[0-9A-F]{6}$/.test(h)?h:null;
 if(reading.hex)$('m-color').value='#'+reading.hex;
 suggest();showUpdate();}
$('m-td').addEventListener('input',readMeasure);
$('m-hex').addEventListener('input',readMeasure);
$('m-color').addEventListener('input',e=>{$('m-hex').value=e.target.value.slice(1).toUpperCase();readMeasure()});

// TD-1 / TD1S over Web Serial: 115200 baud, CSV lines whose last two fields are TD and hex colour.
function parseLine(line){
 const c=line.trim().split(',');if(c.length<2)return null;
 const hex=c[c.length-1].trim().replace(/^#/,''),td=parseFloat(c[c.length-2]);
 if(!/^[0-9A-Fa-f]{6}$/.test(hex)||!isFinite(td)||td<=0||td>100)return null;
 return{td:Math.round(td*100)/100,hex:hex.toUpperCase()}}
let port=null,reader=null;
function log(line){const l=$('td1-log');l.textContent=(l.textContent+line+'\n').split('\n').slice(-60).join('\n');l.scrollTop=l.scrollHeight}
function status(t,ok){const s=$('td1-status');s.textContent=t;s.className=ok?'ok':'dim'}
async function open(p){
 try{await p.open({baudRate:115200})}catch(e){if(!String(e).includes('already open')){status('Could not open: '+e.message);return}}
 port=p;status('Connected — insert filament',true);$('td1-connect').hidden=true;$('td1-disconnect').hidden=false;
 const dec=new TextDecoderStream();p.readable.pipeTo(dec.writable).catch(()=>{});reader=dec.readable.getReader();
 let buf='';
 try{for(;;){const{value,done}=await reader.read();if(done)break;buf+=value;let i;
  while((i=buf.indexOf('\n'))>=0){const line=buf.slice(0,i).replace(/\r$/,'');buf=buf.slice(i+1);
   if(!line.trim())continue;log(line);const r=parseLine(line);
   if(r){setReading(r.td,r.hex,true);status('Reading: TD '+r.td+' · #'+r.hex,true)}}}}
 catch(e){status('Disconnected ('+e.message+')')}
 closed()}
function closed(){port=null;reader=null;$('td1-connect').hidden=false;$('td1-disconnect').hidden=true;
 if(!$('td1-status').textContent.startsWith('Disconnected'))status('Not connected')}
if(!('serial' in navigator)){$('td1-unsupported').hidden=false;$('td1-connect').disabled=true}
else{
 $('td1-connect').addEventListener('click',async()=>{try{open(await navigator.serial.requestPort())}catch(e){status('No device chosen')}});
 $('td1-disconnect').addEventListener('click',async()=>{const p=port;try{await reader.cancel()}catch(e){}
  try{await p.close()}catch(e){}status('Not connected')});
 navigator.serial.addEventListener('connect',e=>{if(!port)open(e.target)});
 navigator.serial.addEventListener('disconnect',()=>status('Disconnected (unplugged)'));
 navigator.serial.getPorts().then(ps=>{if(ps.length===1&&!port)open(ps[0])});
}

// ---- tabs ----
document.querySelectorAll('.tabs button').forEach(b=>b.addEventListener('click',()=>tab(b.dataset.tab)));
function tab(name){document.querySelectorAll('.tabs button').forEach(b=>b.className=b.dataset.tab===name?'primary':'');
 $('tab-add').hidden=name!=='add';$('tab-update').hidden=name!=='update';if(name==='update')listSpools()}

// ---- catalogue ----
async function load(){
 try{cat=await api('/intake/api/catalog')}catch(e){const p=$('load-error');p.textContent='Could not load Spoolman data: '+e.message;p.hidden=false;return}
 $('td-missing').hidden=cat.td_field;
 const v=$('vendor');v.replaceChildren(el('option',{value:'',textContent:'— pick a vendor —'}),
  ...cat.vendors.map(x=>el('option',{value:x.id,textContent:x.name})),el('option',{value:'new',textContent:'+ New vendor…'}));
 $('materials').replaceChildren(...cat.materials.map(m=>el('option',{value:m.material})));
 $('s-location').replaceChildren(el('option',{value:'',textContent:'(none)'}),...cat.locations.map(n=>el('option',{value:n,textContent:n})));
 const q=new URLSearchParams(location.search);
 const fid=parseInt(q.get('filament')),sid=parseInt(q.get('spool'));
 const f=cat.filaments.find(x=>x.id===fid);
 if(f){v.value=f.vendor_id||'';vendorChanged();$('filament').value=f.id;filamentChanged()}else vendorChanged();
 if(sid){tab('update');const s=cat.spools.find(x=>x.id===sid);if(s)pickSpool(s)}
}
$('td-create').addEventListener('click',async()=>{try{await api('/intake/api/td-field',{method:'POST',body:'{}'});$('td-missing').hidden=true;cat.td_field=true}
 catch(e){alert(e.message)}});

const vendorFils=()=>{const v=$('vendor').value;return cat?cat.filaments.filter(f=>String(f.vendor_id)===v):[]};
function vendorChanged(){
 const v=$('vendor').value;$('vendor-new').hidden=v!=='new';
 const fils=vendorFils().sort((a,b)=>(a.material+a.name).localeCompare(b.material+b.name));
 $('filament').replaceChildren(el('option',{value:'new',textContent:'+ New filament…'}),
  ...fils.map(f=>el('option',{value:f.id,textContent:`${f.material} ${f.name}`.trim()+(f.td!=null?` — TD ${f.td}`:'')+` (#${f.id}, ${f.spools} spool${f.spools===1?'':'s'})`})));
 $('filament').value=fils.length?String(fils[0].id):'new';
 if(v&&v!=='new'&&!$('db-q').value){const name=cat.vendors.find(x=>String(x.id)===v)?.name;if(name)$('db-q').value=name+' '}
 filamentChanged();}
$('vendor').addEventListener('change',vendorChanged);
function filamentChanged(){
 const isNew=$('filament').value==='new';$('fil-new').hidden=!isNew;
 const f=cat&&cat.filaments.find(x=>String(x.id)===$('filament').value);
 $('fil-existing').hidden=!f;$('fil-update-td-row').hidden=!f;
 if(f){$('fil-existing').replaceChildren(swatch(f.color_hex),`${f.material} ${f.name} · TD ${f.td??'not set'} · `+
  `${f.weight?f.weight+' g':'no weight'} · ${f.spools} spool${f.spools===1?'':'s'} already`)}
 suggest();}
$('filament').addEventListener('change',filamentChanged);

function dist(a,b){if(!a||!b)return 999;const p=h=>[0,2,4].map(i=>parseInt(h.slice(i,i+2),16));
 const x=p(a),y=p(b);return Math.hypot(x[0]-y[0],x[1]-y[1],x[2]-y[2])}
function suggest(){
 const box=$('fil-suggest');box.replaceChildren();if(!cat||!reading.hex||$('filament').value!=='new')return;
 const near=vendorFils().filter(f=>dist(f.color_hex,reading.hex)<45&&(reading.td==null||f.td==null||Math.abs(f.td-reading.td)<=0.6))
  .sort((a,b)=>dist(a.color_hex,reading.hex)-dist(b.color_hex,reading.hex)).slice(0,3);
 for(const f of near){const b=el('button',{type:'button'},swatch(f.color_hex),`Looks like ${f.material} ${f.name} (#${f.id}) — use it`);
  b.addEventListener('click',()=>{$('filament').value=f.id;filamentChanged()});box.append(b,' ')}}

// ---- SpoolmanDB ----
let dbTimer=null;
$('db-q').addEventListener('input',()=>{clearTimeout(dbTimer);dbTimer=setTimeout(dbSearch,350)});
async function dbSearch(){
 const q=$('db-q').value.trim(),box=$('db-results');if(q.length<2){box.replaceChildren();return}
 let hits;try{hits=await api('/intake/api/spoolmandb?q='+encodeURIComponent(q))}catch(e){box.replaceChildren(el('span',{className:'bad',textContent:e.message}));return}
 if(!hits.length){box.replaceChildren(el('span',{className:'dim',textContent:'No matches.'}));return}
 box.replaceChildren(...hits.map(h=>{const b=el('button',{type:'button'},swatch(h.color_hex),
  `${h.manufacturer} — ${h.name} (${h.material}, ${h.weight} g, ${h.diameter} mm)`);b.addEventListener('click',()=>dbUse(h));return b}))}
function dbUse(h){
 dbPick=h;$('db-results').replaceChildren();
 const set=(id,v)=>{if(v!=null)$(id).value=v};
 set('f-name',h.name);set('f-material',h.material);set('f-density',h.density);set('f-diameter',h.diameter);
 set('f-weight',h.weight);set('f-spool-weight',h.spool_weight);set('f-nozzle',h.extruder_temp);set('f-bed',h.bed_temp);
 $('db-picked').hidden=false;$('db-picked').replaceChildren(swatch(h.color_hex),'From SpoolmanDB: '+h.id);
 $('use-db-color').hidden=!h.color_hex;
 if(!reading.hex&&h.color_hex)setReading(null,h.color_hex.toUpperCase(),false);
 const v=$('vendor');if(!v.value||v.value==='new'){const m=cat.vendors.find(x=>x.name.toLowerCase()===h.manufacturer.toLowerCase());
  if(m){v.value=m.id;vendorChanged();$('filament').value='new';filamentChanged()}else{v.value='new';$('vendor-new').hidden=false;$('vendor-new').value=h.manufacturer}}}
$('use-db-color').addEventListener('click',()=>{if(dbPick&&dbPick.color_hex)setReading(null,dbPick.color_hex.toUpperCase(),false)});
$('f-material').addEventListener('change',()=>{const m=cat&&cat.materials.find(x=>x.material.toLowerCase()===$('f-material').value.trim().toLowerCase());
 if(m){if(!$('f-density').value)$('f-density').value=m.density;if(!$('f-nozzle').value&&m.extruder_temp)$('f-nozzle').value=m.extruder_temp;
  if(!$('f-bed').value&&m.bed_temp)$('f-bed').value=m.bed_temp}});
['f-name','f-material'].forEach(id=>$(id).addEventListener('input',()=>{if(dbPick){dbPick=null;$('db-picked').hidden=true;$('use-db-color').hidden=true}}));

// ---- add ----
const num=id=>{const v=$(id).value.trim();return v===''?null:Number(v)};
const str=id=>$(id).value.trim()||null;
$('add-spool').addEventListener('click',async()=>{
 const body={count:num('s-count')||1,remaining_weight:num('s-remaining'),location:str('s-location'),lot_nr:str('s-lot'),
  comment:str('s-comment'),td:reading.td};
 const fv=$('filament').value,vv=$('vendor').value;
 if(fv!=='new'){body.filament_id=Number(fv);body.update_td=$('fil-update-td').checked}
 else{
  if(vv==='new')body.vendor_name=str('vendor-new');else if(vv)body.vendor_id=Number(vv);
  if(!body.vendor_id&&!body.vendor_name)return msg('add-msg','Pick a vendor or type a new one.');
  if(!str('f-name')||!str('f-material')||!num('f-density'))return msg('add-msg','Name, material and density are needed.');
  body.filament={name:str('f-name'),material:str('f-material'),density:num('f-density'),diameter:num('f-diameter')||1.75,
   weight:num('f-weight'),spool_weight:num('f-spool-weight'),extruder_temp:num('f-nozzle'),bed_temp:num('f-bed'),
   color_hex:reading.hex,external_id:dbPick&&$('db-picked').hidden===false?dbPick.id:null}}
 if(body.td!=null&&cat&&!cat.td_field)return msg('add-msg','Create the td field first (button at the top).');
 $('add-spool').disabled=true;msg('add-msg','Adding…',true);
 try{const r=await api('/intake/api/spools',{method:'POST',body:JSON.stringify(body)});location.href=r.next}
 catch(e){msg('add-msg',e.message)}finally{$('add-spool').disabled=false}});

// ---- update existing ----
function listSpools(){
 if(!cat)return;const q=$('spool-q').value.toLowerCase().trim(),list=$('spool-list');
 const rows=cat.spools.filter(s=>!q||`#${s.id} ${s.id} ${s.label} ${s.location}`.toLowerCase().includes(q)).slice(0,80);
 list.replaceChildren(...rows.map(s=>{const b=el('button',{type:'button',className:'pick'+(picked&&picked.id===s.id?' on':'')},swatch(s.color_hex),
  `#${s.id} ${s.label}`,el('span',{className:'dim',textContent:` · ${s.location||'no location'} · TD ${s.td??'—'}`}));
  b.addEventListener('click',()=>pickSpool(s));return b}));
 if(!rows.length)list.replaceChildren(el('p',{className:'dim',textContent:'No spools match.'}))}
$('spool-q').addEventListener('input',listSpools);
function pickSpool(s){picked=s;$('upd-panel').hidden=false;$('upd-msg').textContent='';showUpdate();listSpools();
 $('upd-panel').scrollIntoView({behavior:'smooth',block:'nearest'})}
function showUpdate(){
 if(!picked||!cat)return;const f=cat.filaments.find(x=>x.id===picked.filament_id)||{};
 $('upd-title').textContent=`Spool #${picked.id} · ${picked.label} · filament #${picked.filament_id}`;
 $('upd-cur-td').textContent=f.td??'—';$('upd-new-td').textContent=reading.td??'no reading';
 $('upd-cur-hex').replaceChildren(swatch(f.color_hex),f.color_hex||'—');$('upd-new-hex').replaceChildren(swatch(reading.hex),reading.hex||'no reading');
 const others=(f.spools||1)-1;$('upd-shared').hidden=others<1;
 $('upd-shared').textContent=`This filament is shared by ${others} other spool${others===1?'':'s'}; they get the new values too.`}
$('upd-apply').addEventListener('click',async()=>{
 if(!picked)return;const body={};
 if($('upd-td').checked&&reading.td!=null)body.td=reading.td;
 if($('upd-hex').checked&&reading.hex)body.color_hex=reading.hex;
 if(!Object.keys(body).length)return msg('upd-msg','Take a reading (or type one) and tick what to save.');
 if(body.td!=null&&!cat.td_field)return msg('upd-msg','Create the td field first (button at the top).');
 try{const r=await api(`/intake/api/filaments/${picked.filament_id}/measure`,{method:'POST',body:JSON.stringify(body)});
  const f=cat.filaments.find(x=>x.id===picked.filament_id);
  if(f){if(body.td!=null)f.td=r.filament.td;if(body.color_hex)f.color_hex=r.filament.color_hex}
  cat.spools.filter(s=>s.filament_id===picked.filament_id).forEach(s=>{if(body.td!=null)s.td=r.filament.td;if(body.color_hex)s.color_hex=r.filament.color_hex});
  msg('upd-msg','Saved ✓',true);showUpdate();listSpools()}catch(e){msg('upd-msg',e.message)}});

load();
})();
"""
