"""Writing NFC tags with a USB reader on somebody's computer (optional).

A browser can't use such a reader, and spooltag runs elsewhere. So a small helper
(static/spooltag-writer.py) runs on the computer with the reader and connects out to spooltag:

  browser  --"write /s/42 with Haven"-->  spooltag  <--"anything to write?"--  helper on Haven

  /api/writer/...        the helper: pair with a one-time code, then a bearer token
  /api/writers, /api/writer-jobs/...   the web pages (admin)

Write requests live in memory only, one per computer, for about a minute. The helper has to ask
for a go-ahead right before it writes ("start"), so an expired, cancelled or forgotten request can't
end up on a tag. A tag that holds something else is only replaced after a confirmation for that
tag's own id. Nothing here runs, and no button shows, until a computer is paired.
"""
import hashlib
import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from html import escape
from typing import Any, Callable, Optional

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .auth import LoginLimiter

PROTOCOL = 1
ONLINE_SECONDS = 10         # a helper reports in every 2 s
JOB_SECONDS = 60            # to put a tag on the reader, or to confirm a replacement
MAX_JOB_SECONDS = 180       # however often tags are swapped meanwhile
WRITING_SECONDS = 20
PAIR_SECONDS = 600
MAX_NAME = 40
MAX_BODY = 16 * 1024
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"      # no 0/O, 1/I
HELPER_PATH = os.path.join(os.path.dirname(__file__), "static", "spooltag-writer.py")
UID_RE = re.compile(r"^[0-9a-f]{0,40}$")
ACTIVE = ("waiting", "confirm", "writing")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class Presence:
    seen: float
    reader: str = ""
    problem: str = ""


@dataclass
class Job:
    id: str
    writer: str
    url: str
    label: str
    created: float
    expires: float
    state: str = "waiting"      # waiting, confirm, writing, then written, failed, expired or cancelled
    ignore_uid: str = ""        # the tag just written, when writing several in a row
    uid: str = ""               # the tag on the reader
    current: str = ""           # what that tag holds now (state confirm)
    replace_uid: str = ""       # the one tag that may be overwritten
    problem: str = ""
    already: bool = False


class Hub:
    """Who is connected, and what is being written. In memory on purpose: a restart forgets it."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.presence: dict[str, Presence] = {}
        self.jobs: dict[str, Job] = {}
        self.code, self.code_expires = "", 0.0

    # Pairing
    def new_code(self) -> str:
        self.code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
        self.code_expires = self.clock() + PAIR_SECONDS
        return f"{self.code[:4]}-{self.code[4:]}"

    def code_ok(self, code: str) -> bool:
        given = re.sub(r"[\s-]", "", code).upper().encode()
        return bool(self.code) and self.clock() < self.code_expires and secrets.compare_digest(given, self.code.encode())

    def forget(self, writer_id: str) -> None:
        self.presence.pop(writer_id, None)
        for job in self.jobs.values():
            if job.writer == writer_id and job.state in ACTIVE:
                job.state = "cancelled"

    # Computers
    def online(self, writer_id: str) -> Optional[Presence]:
        p = self.presence.get(writer_id)
        return p if p and self.clock() - p.seen < ONLINE_SECONDS else None

    def touch(self, writer_id: str) -> None:
        if writer_id in self.presence:
            self.presence[writer_id].seen = self.clock()

    # Jobs
    def tick(self) -> None:
        now = self.clock()
        for job in list(self.jobs.values()):
            if job.state in ACTIVE and now >= job.expires:
                if job.state == "writing":
                    job.state, job.problem = "failed", "The computer stopped answering while writing. Check this tag."
                else:
                    job.state = "expired"
            if now - job.created > 900:
                del self.jobs[job.id]

    def active(self, writer_id: str) -> Optional[Job]:
        self.tick()
        return next((j for j in self.jobs.values() if j.writer == writer_id and j.state in ACTIVE), None)

    def job(self, job_id: str) -> Optional[Job]:
        self.tick()
        return self.jobs.get(job_id)

    def create(self, writer_id: str, url: str, label: str, ignore_uid: str = "") -> Job:
        now = self.clock()
        job = Job(secrets.token_urlsafe(9), writer_id, url, label, now, now + JOB_SECONDS, ignore_uid=ignore_uid)
        self.jobs[job.id] = job
        return job

    def extend(self, job: Job) -> None:
        now = self.clock()
        job.expires = max(job.expires, min(now + JOB_SECONDS, job.created + MAX_JOB_SECONDS))

    def event(self, job: Job, body: dict) -> dict:
        """What the helper tells about a job; the answer says whether it still stands."""
        kind, uid = body.get("event"), str(body.get("uid") or "").lower()
        if not UID_RE.match(uid):
            uid = ""
        problem = clean(body.get("problem") or body.get("error"), 200)
        if job.state in ("written", "failed", "expired", "cancelled"):
            # A result that comes in late is still the truth about the tag, if a go-ahead was given.
            if kind == "written" and job.state == "failed" and job.uid == uid and uid:
                job.state, job.problem = "written", ""
            return {"active": False, "go": False}
        if kind == "written" and (job.state == "writing" or body.get("already") is True):
            job.state, job.uid, job.problem, job.already = "written", uid, "", body.get("already") is True
        elif kind == "failed":
            job.state, job.problem = "failed", problem or "The tag wasn't written."
        elif kind == "start" and job.state in ("waiting", "confirm"):
            go = bool(uid) and uid != job.ignore_uid and (body.get("replaces") is False or uid == job.replace_uid)
            if go:
                job.state, job.uid, job.expires = "writing", uid, self.clock() + WRITING_SECONDS
            return {"active": go, "go": go}
        elif kind == "occupied" and job.state in ("waiting", "confirm"):
            if job.state != "confirm" or job.uid != uid:      # another tag: an earlier "yes" wasn't for this one
                job.replace_uid = ""
                self.extend(job)
            job.state, job.uid, job.problem = "confirm", uid, ""
            job.current = clean(body.get("current"), 200) or "other data"
        elif kind == "waiting" and job.state in ("waiting", "confirm"):
            job.state, job.uid, job.current, job.replace_uid, job.problem = "waiting", "", "", "", problem
        return {"active": job.state in ACTIVE, "replace_uid": job.replace_uid or None,
                "expires_in": round(max(job.expires - self.clock(), 0), 1)}


def clean(value: Any, limit: int) -> str:
    return "".join(c for c in value if c.isprintable())[:limit].strip() if isinstance(value, str) else ""


async def json_body(request: Request) -> Optional[dict]:
    """The request's JSON object, or None if it's too big or something else."""
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            return None
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def error(text: str, code: int = 400) -> JSONResponse:
    return JSONResponse({"error": text}, code)


def register(app: FastAPI, hub: Hub, store_of: Callable[[Request], Any],
             resolve: Callable[[Request, str], tuple[str, str, Optional[int], str]],
             settings_page: Callable[..., HTMLResponse], saved: Callable[[str], RedirectResponse],
             admin: list) -> None:
    """`resolve` turns a tag path ("/s/42") into (url, label, spool id, error)."""
    limiter = LoginLimiter()
    with open(HELPER_PATH, "rb") as f:
        helper = f.read()

    # The helper ----------------------------------------------------------------------------

    @app.get("/writer/spooltag-writer.py")
    async def download():
        return Response(helper, media_type="text/x-python", headers={
            "Content-Disposition": 'attachment; filename="spooltag-writer.py"', "Cache-Control": "no-cache"})

    @app.post("/api/writer/pair")
    async def pair(request: Request):
        key = request.client.host if request.client else "unknown"
        if limiter.blocked(key):
            return error("Too many wrong codes. Wait 15 minutes and try again.", 429)
        body = await json_body(request)
        if body is None:
            return error("Bad request.")
        if not hub.code_ok(str(body.get("code") or "")):
            limiter.fail(key)
            return error("That code is wrong or has expired. Get a new one under Settings > NFC writers.", 403)
        name = clean(body.get("name"), MAX_NAME)
        if not name:
            return error("Give this computer a name with --name.")
        store = store_of(request)
        if any(w[1].casefold() == name.casefold() for w in store.writers()):
            return error(f"A computer named {name} is already paired. Remove it in Settings, or use --name.", 409)
        hub.code = ""                                   # works once
        limiter.reset(key)
        token = secrets.token_urlsafe(32)
        store.add_writer(secrets.token_hex(6), name, token_hash(token))
        return {"name": name, "token": token}

    def writer_of(request: Request) -> Optional[str]:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        return store_of(request).writer_by_token(token_hash(token)) if scheme == "Bearer" and token else None

    unpaired = "This computer isn't paired with Spooltag (any more)."

    @app.post("/api/writer/poll")
    async def poll(request: Request):
        writer = writer_of(request)
        if writer is None:
            return error(unpaired, 401)
        body = await json_body(request)
        if body is None:
            return error("Bad request.")
        if body.get("protocol") != PROTOCOL:
            hub.presence[writer] = Presence(hub.clock(), "", "The helper is another version: download it again")
            return error("This helper doesn't match Spooltag's version. Download it again from Settings.", 409)
        reader = clean(body.get("reader"), 120)
        hub.presence[writer] = Presence(hub.clock(), reader,
                                        "" if reader else clean(body.get("problem"), 200) or "No NFC reader found")
        job = hub.active(writer)
        if job is None or job.state == "writing":       # writing: the helper was restarted half-way
            return {"job": None}
        return {"job": {"id": job.id, "url": job.url, "ignore_uid": job.ignore_uid or None,
                        "replace_uid": job.replace_uid or None,
                        "expires_in": round(max(job.expires - hub.clock(), 0), 1)}}

    @app.post("/api/writer/jobs/{job_id}")
    async def job_event(request: Request, job_id: str):
        writer = writer_of(request)
        if writer is None:
            return error(unpaired, 401)
        body = await json_body(request)
        if body is None:
            return error("Bad request.")
        hub.touch(writer)
        job = hub.job(job_id)
        if job is None or job.writer != writer:
            return {"active": False, "go": False}
        before, replaced = job.state, job.current if job.replace_uid else ""
        answer = hub.event(job, body)
        if job.state == "written" and before != "written" and not job.already:
            store = store_of(request)
            name = next((w[1] for w in store.writers() if w[0] == writer), "")
            spool = re.search(r"/s/([0-9]+)$", job.url)
            store.log("write-tag", int(spool[1]) if spool else None, "" if spool else job.label,
                      f"with {name}" + (f", replacing {replaced}" if replaced else ""))
        return answer

    # The web pages -------------------------------------------------------------------------

    def status(request: Request) -> list[dict]:
        out = []
        for writer_id, name, _created in store_of(request).writers():
            p = hub.online(writer_id)
            out.append({"id": writer_id, "name": name, "online": p is not None,
                        "ready": bool(p and p.reader), "text": status_text(p)})
        return out

    def shown(job: Job) -> dict:
        return {"id": job.id, "state": job.state, "label": job.label, "uid": job.uid, "current": job.current,
                "problem": job.problem, "already": job.already, "confirmed": bool(job.replace_uid),
                "online": hub.online(job.writer) is not None,
                "expires_in": int(max(job.expires - hub.clock(), 0))}

    @app.get("/api/writers", dependencies=admin)
    async def writers(request: Request):
        return {"writers": status(request)}

    @app.post("/api/writer-jobs", dependencies=admin)
    async def create_job(request: Request):
        body = await json_body(request)
        if body is None:
            return error("Bad request.")
        writer = next((w for w in status(request) if w["id"] == body.get("writer")), None)
        if writer is None:
            return error("Pick a computer to write with.")
        if not writer["ready"]:
            return error(f"{writer['name']}: {writer['text']}.", 409)
        url, label, _spool, problem = resolve(request, str(body.get("path") or ""))
        if problem:
            return error(problem)
        if busy := hub.active(writer["id"]):
            return error(f"{writer['name']} is already waiting to write {busy.label}. "
                         f"Cancel that first, or wait a minute.", 409)
        previous = hub.job(str(body.get("after") or ""))
        ignore = previous.uid if previous and previous.writer == writer["id"] and previous.state == "written" else ""
        return shown(hub.create(writer["id"], url, label, ignore))

    @app.get("/api/writer-jobs/{job_id}", dependencies=admin)
    async def get_job(job_id: str):
        job = hub.job(job_id)
        return shown(job) if job else error("That request is gone.", 404)

    @app.post("/api/writer-jobs/{job_id}/replace", dependencies=admin)
    async def replace(request: Request, job_id: str):
        body, job = await json_body(request), hub.job(job_id)
        if job is None or job.state != "confirm" or not body or not job.uid or body.get("uid") != job.uid:
            return error("The tag on the reader changed. Look at it again.", 409)
        job.replace_uid = job.uid
        return shown(job)

    @app.post("/api/writer-jobs/{job_id}/cancel", dependencies=admin)
    async def cancel(job_id: str):
        job = hub.job(job_id)
        if job and job.state in ("waiting", "confirm"):
            job.state = "cancelled"
        return shown(job) if job else error("That request is gone.", 404)

    @app.post("/settings/writers/pair", dependencies=admin)
    async def pair_code(request: Request):
        return settings_page(request, pair_code=hub.new_code())

    @app.post("/settings/writers/{writer_id}/delete", dependencies=admin)
    async def remove(request: Request, writer_id: str):
        store = store_of(request)
        name = next((w[1] for w in store.writers() if w[0] == writer_id), "That computer")
        store.delete_writer(writer_id)
        hub.forget(writer_id)
        return saved(f"{name} removed. It can't write tags any more.")

    app.state.writer_status = status        # for the pages built elsewhere


def status_text(p: Optional[Presence]) -> str:
    if p is None:
        return "not connected"
    return f"ready ({p.reader})" if p.reader else f"connected, no reader: {p.problem}"


# Page parts ----------------------------------------------------------------------------------------

def mark(w: dict) -> str:
    look = "ok" if w["ready"] else "warn" if w["online"] else "dim"
    return f'<span class="{look}" data-writer="{escape(w["id"])}">{escape(w["text"])}</span>'


def picker(writers: list[dict], several: str = "") -> str:
    """The "Write with" box above the tags. `several`: label of the button that writes every spool shown."""
    options = "".join(f'<option value="{escape(w["id"])}">{escape(w["name"])}</option>' for w in writers)
    batch = f' <button type="button" id="write-all">{escape(several)}</button>' if several else ""
    return (f'<div class="card" id="writer-box"><label for="writer">Write tags with</label>'
            f'<select id="writer">{options}</select><div id="writer-status" class="dim" role="status"></div>'
            f'{batch}</div>'
            f'<dialog id="write-dialog" aria-labelledby="write-title"><h3 id="write-title"></h3>'
            f'<p id="write-text" role="status"></p><p id="write-current"></p><div class="row">'
            f'<button type="button" class="danger" id="write-replace">Replace what\'s on it</button>'
            f'<button type="button" class="primary" id="write-again">Try again</button>'
            f'<button type="button" id="write-close">Cancel</button></div></dialog>')


def instructions(base: str, code: str, agent: str) -> str:
    """The commands for each system, with the one this browser runs on opened."""
    url = f"{base}/writer/spooltag-writer.py"
    pair = f"spooltag-writer.py pair {base} {code}"
    unix = f"mkdir -p ~/spooltag && cd ~/spooltag\ncurl -fO {url}\npython3 {pair}\n"
    systems = [
        ("Windows", "Windows" in agent,
         f"mkdir -Force ~\\spooltag; cd ~\\spooltag\ncurl.exe -fO {url}\npy {pair}\n"
         f"py spooltag-writer.py autostart on\npy spooltag-writer.py",
         "In PowerShell. Needs Python from python.org (or: winget install Python.Python.3.13). The fourth line "
         "starts the helper at every login, the last one starts it now. Windows stops its smart card service "
         "while no reader is plugged in; that's normal."),
        ("Linux with a desktop", "Linux" in agent and "Android" not in agent,
         "sudo apt install pcscd curl\n" + unix + "python3 spooltag-writer.py autostart on\npython3 spooltag-writer.py",
         "For Debian, Ubuntu, Linux Mint. The last line starts it now, the one before at every login. An ACR122U "
         "needs one more step: see Troubleshooting in the README."),
        ("Raspberry Pi or Linux without a desktop", False,
         "sudo apt install pcscd polkitd curl\n" + unix + "sudo python3 spooltag-writer.py service on",
         "Works over SSH. The last line runs the helper in the background, also after a restart. An ACR122U needs "
         "one more step: see Troubleshooting in the README."),
        ("macOS", "Mac OS X" in agent and "Mobile" not in agent, unix + "python3 spooltag-writer.py",
         "To start it at login, add it to your login items."),
    ]
    return "".join(f'<details{" open" if is_open else ""}><summary>{escape(name)}</summary>'
                   f'<pre style="overflow-x:auto"><code>{escape(commands)}</code></pre><p class="dim">{escape(note)}</p>'
                   f'</details>' for name, is_open, commands, note in systems)


def settings_section(writers: list[dict], base: str, code: str = "", agent: str = "") -> str:
    rows = "".join(
        f'<li class="row"><span><b>{escape(w["name"])}</b> {mark(w)}</span>'
        f'<form method="post" action="/settings/writers/{escape(w["id"])}/delete" '
        f'data-confirm="{escape("Remove " + w["name"] + "? It can no longer write tags.")}">'
        f'<button class="danger">Remove</button></form></li>' for w in writers)
    listed = f'<div class="card"><ul class="plain">{rows}</ul></div>' if rows else ""
    shown = (f'<div class="card"><h3>Pair a computer</h3><div class="big"><code>{escape(code)}</code></div>'
             f'<p class="dim">Works once, for 10 minutes. On the computer with the reader:</p>'
             f'{instructions(base, code, agent)}'
             f'<p class="dim">You can also <a href="/writer/spooltag-writer.py">download the helper</a> here. '
             f'It appears under the computer\'s own name. Add <code>--name Workbench</code> to the '
             f'pair command for another one.</p></div>' if code else "")
    return (f'<h2 id="writers">NFC writers (optional)</h2>'
            f'<p class="dim">Write tags from a computer with a USB NFC reader. It needs a small helper program on '
            f'that computer. Writing tags with a phone works without any of this.</p>{listed}{shown}'
            f'<form method="post" action="/settings/writers/pair#writers"><button>'
            f'{"New code" if code else "Pair a computer"}</button></form>')


WRITER_JS = """
(()=>{const $=i=>document.getElementById(i),box=$('writer'),dlg=$('write-dialog');let writers=[],job=null,timer=0,queue=[],total=0,last='';
const api=async(path,body)=>{const r=await fetch(path,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{});
if(r.redirected){location.href='/login?next='+encodeURIComponent(location.pathname);throw new Error('Log in first')}
const d=await r.json();if(!r.ok)throw new Error(d.error||'Error '+r.status);return d};
const look=w=>w.ready?'ok':w.online?'warn':'dim';
const show=()=>{document.querySelectorAll('[data-writer]').forEach(e=>{const w=writers.find(x=>x.id===e.dataset.writer);
e.textContent=w?w.text:'removed';e.className=w?look(w):'dim'});
if(!box)return;const w=writers.find(x=>x.id===box.value);$('writer-status').textContent=w?w.name+': '+w.text:'This computer was removed';
$('writer-status').className=w?look(w):'dim'};
const refresh=async()=>{if(!document.hidden){try{writers=(await api('/api/writers')).writers;show()}catch(e){if(box){$('writer-status').textContent='Spooltag is not answering';$('writer-status').className='bad'}}}
setTimeout(refresh,3000)};
if(box){try{const s=localStorage.getItem('spooltag-writer');if([...box.options].some(o=>o.value===s))box.value=s}catch(e){}
box.addEventListener('change',()=>{try{localStorage.setItem('spooltag-writer',box.value)}catch(e){}show()})}
refresh();if(!box)return;
const view=(title,text,cls,o={})=>{$('write-title').textContent=title;$('write-text').textContent=text;$('write-text').className=cls;
$('write-current').textContent=o.current||'';$('write-replace').hidden=!o.replace;$('write-again').hidden=!o.again;
$('write-close').textContent=o.done?'Close':'Cancel';if(!dlg.open)dlg.showModal()};
const title=l=>(total>1?(total-queue.length)+' of '+total+': ':'')+'Write '+l;
let item=null;
const start=async(after)=>{clearTimeout(timer);job=null;const name=box.selectedOptions[0].text;view(title(item.label),'Asking '+name+'…','dim');
try{job=await api('/api/writer-jobs',{writer:box.value,path:item.path,after});if(!dlg.open){cancel();return}draw(job)}catch(e){view(title(item.label),e.message,'bad',{again:true,done:true})}};
const draw=j=>{const name=box.selectedOptions[0].text,t=title(j.label),left=' ('+j.expires_in+' s)';
if(j.state==='waiting'){if(!j.online)view(t,name+' stopped answering. Nothing is written without it.'+left,'warn');
else view(t,(j.problem||'Put the tag on the reader at '+name+'.')+left,j.problem?'warn':'')}
else if(j.state==='confirm'){if(j.confirmed)view(t,'Replacing…','');else view(t,'This tag is already used. Replace it, or put another tag on the reader.'+left,'warn',{current:'It holds: '+j.current,replace:true})}
else if(j.state==='writing')view(t,'Writing… keep the tag still.','');
else if(j.state==='written'){last=j.id;if(queue.length){item=queue.shift();start(last);return}
view(t,j.already?'\\u2713 This tag already had this address.':'\\u2713 Written and checked.'+(total>1?' All '+total+' done.':''),'ok',{done:true});return}
else{view(t,j.state==='expired'?'No tag in time, so nothing was written.':j.state==='cancelled'?'Cancelled. Nothing was written.':j.problem,j.state==='failed'?'bad':'warn',{again:true,done:true});return}
timer=setTimeout(async()=>{try{const id=j.id,n=await api('/api/writer-jobs/'+id);if(job&&job.id===id){job=n;draw(n)}}catch(e){if(job&&job.id===j.id)view(t,e.message,'bad',{again:true,done:true})}},700)};
const cancel=()=>{clearTimeout(timer);if(job&&['waiting','confirm'].includes(job.state))navigator.sendBeacon('/api/writer-jobs/'+job.id+'/cancel');job=null;queue=[]};
const pick=b=>({path:b.dataset.write,label:b.dataset.label});
document.querySelectorAll('button.write').forEach(b=>b.addEventListener('click',()=>{queue=[];total=1;item=pick(b);start('')}));
const all=$('write-all');if(all)all.addEventListener('click',()=>{const list=[...document.querySelectorAll('button.write[data-write^="/s/"]')].filter(b=>b.offsetParent).map(pick);
if(!list.length)return;if(!confirm('Write '+list.length+' spool tag'+(list.length>1?'s':'')+', one after another?'))return;total=list.length;item=list.shift();queue=list;start('')});
$('write-replace').addEventListener('click',async()=>{const j=job;if(!j)return;$('write-replace').hidden=true;try{await api('/api/writer-jobs/'+j.id+'/replace',{uid:j.uid})}catch(e){$('write-text').textContent=e.message}});
$('write-again').addEventListener('click',()=>start(total>1?last:''));
$('write-close').addEventListener('click',()=>dlg.close());dlg.addEventListener('close',cancel);window.addEventListener('pagehide',cancel);
})();
"""
