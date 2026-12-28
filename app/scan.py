"""The Scan page: keep it open and tap tags, with nothing to press between taps.

  GET  /scan              the page (no login, like the tags themselves)
  GET  /static/scan.js    its script

The page reads tags itself with Web NFC (Chrome on Android, over https or on localhost, while the page
is on screen), so Android shows no notification and opens no new page. Each tag's path is POSTed to its
normal scan route, which pairs scans by this browser's cookie, and the answer is shown in the page.
"""
from html import escape

from . import pages


def page(base: str) -> str:
    body = f"""<div id="scan" data-base="{escape(base)}">
<p id="scan-unsupported" class="card bad" hidden></p>
<div id="scan-start" class="card" hidden><div class="big">Scan tags</div>
 <p class="dim">Tap Start once and allow NFC. Then hold the phone to one tag after another: a spool, then its tool
 or storage tag, in either order.</p>
 <button id="scan-go" class="primary" style="font-size:1.3rem;padding:14px 28px">Start scanning</button></div>
<div id="scan-live" hidden>
 <div class="row"><b id="scan-status" class="ok" role="status"></b><button id="scan-reset">Start over</button></div>
 <div id="scan-result" aria-live="polite"></div>
 <h2>This session</h2><ul id="scan-log" class="plain"><li class="dim">Nothing yet.</li></ul>
</div></div>"""
    return pages.page("Scan", body, script=pages.versioned("/static/scan.js", SCAN_JS))


SCAN_JS = r"""
(()=>{
const $=id=>document.getElementById(id),root=$('scan');
const TAG=/^\/(s\/[0-9]{1,10}|t\/([a-z0-9-]{1,32}\/)?[0-9]{1,3}|l\/[a-z0-9-]{1,32})\/?$/;
const REPEAT=2500;      // a phone resting on a tag can read it again and again
const READY='Ready. Tap a tag.';
let running=false,audio=null,lock=null,lastPath='',lastAt=0,queue=Promise.resolve();

function show(html){$('scan-result').replaceChildren(...html)}
function card(text,cls){const d=document.createElement('div');d.className='card '+(cls||'');d.textContent=text;return d}
function status(text,cls){const s=$('scan-status');s.textContent=text;s.className=cls||'ok'}
function log(text,cls){const l=$('scan-log');if(l.firstChild&&l.firstChild.className==='dim')l.replaceChildren();
 const li=document.createElement('li');li.className=cls;
 li.textContent=new Date().toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'})+'  '+text;
 l.prepend(li);while(l.children.length>30)l.lastChild.remove()}
function beep(freqs){if(!audio)return;try{freqs.forEach((f,i)=>{const o=audio.createOscillator(),g=audio.createGain(),
 t=audio.currentTime+i*.13;o.frequency.value=f;g.gain.value=.15;o.connect(g);g.connect(audio.destination);
 o.start(t);o.stop(t+.11)})}catch(e){}}
function fail(text){show([card(text,'bad')]);status(READY);log(text,'bad');beep([220,160])}

async function stayAwake(){try{if('wakeLock' in navigator&&document.visibilityState==='visible')
 lock=await navigator.wakeLock.request('screen')}catch(e){}}

// The tag's own address -> its path, or '' if it isn't one of this Spooltag's tags.
function tagPath(message){
 for(const r of message.records){
  if(r.recordType==='smart-poster'){try{const p=tagPath({records:r.toRecords()});if(p)return p}catch(e){}continue}
  if(r.recordType!=='url'&&r.recordType!=='absolute-url')continue;
  try{const u=new URL(new TextDecoder().decode(r.data));let base='';try{base=new URL(root.dataset.base).host}catch(e){}
   if((u.host===location.host||u.host===base)&&TAG.test(u.pathname))return u.pathname.replace(/\/$/,'')}catch(e){}
 }
 return ''}

async function send(path){
 status('Reading…','warn');
 let r,text;
 try{r=await fetch(path,{method:'POST'});text=await r.text()}
 catch(e){lastPath='';return fail("Can't reach Spooltag. Check the phone's Wi-Fi, then tap the tag again.")}
 if(!(r.headers.get('content-type')||'').startsWith('text/html')){lastPath='';
  return fail('Spooltag answered with an error ('+r.status+'). Tap the tag again.')}
 const main=new DOMParser().parseFromString(text,'text/html').querySelector('main');
 if(!main){lastPath='';return fail("Spooltag's answer couldn't be read. Tap the tag again.")}
 const nav=main.querySelector('nav');if(nav)nav.remove();
 const h=main.querySelector('h1'),bad=!r.ok||!!(h&&h.classList.contains('bad'));
 const big=[...main.querySelectorAll('.big')].map(b=>b.textContent.trim());
 const paired=!!(h&&(h.classList.contains('ok')||h.classList.contains('warn')));
 const title=h?h.textContent.trim():'Scanned';
 show([...main.childNodes].map(n=>document.adoptNode(n)));
 if(bad){log(title+(big[0]?' '+big[0]:''),'bad');beep([220,160]);lastPath=''}
 else if(paired){log(title+' '+big.join(' · '),h.className);beep([660,990])}
 else beep([660]);
 status(READY);window.scrollTo(0,0)}

function onReading(e){
 const path=tagPath(e.message),key=path||'?',now=Date.now();
 const again=key===lastPath&&now-lastAt<REPEAT;
 lastPath=key;lastAt=now;
 if(again)return;
 if(!path)return fail("That isn't one of this Spooltag's tags.");
 queue=queue.then(()=>send(path)).catch(()=>fail('Something went wrong. Tap the tag again.'))}

async function start(){
 if(running)return;
 try{audio=audio||new (window.AudioContext||window.webkitAudioContext)();audio.resume()}catch(e){}
 const reader=new NDEFReader();
 reader.onreading=onReading;
 reader.onreadingerror=()=>fail("Couldn't read that tag. Hold the phone still on it and try again.");
 try{await reader.scan()}catch(e){
  const why=e.name==='NotAllowedError'?'NFC is blocked for this page. Tap the icon left of the address, then Permissions, and allow NFC.':
   e.name==='NotSupportedError'?"This phone has no NFC, or Chrome can't use it.":
   e.name==='NotReadableError'?"NFC is off. Turn it on in the phone's settings, then tap Start again.":'NFC did not start: '+e.message;
  $('scan-unsupported').textContent=why;$('scan-unsupported').hidden=false;$('scan-start').hidden=false;return}
 running=true;$('scan-unsupported').hidden=true;$('scan-start').hidden=true;$('scan-live').hidden=false;
 status(READY);stayAwake()}

$('scan-go').addEventListener('click',start);
$('scan-reset').addEventListener('click',async()=>{try{await fetch('/pending/clear',{method:'POST',redirect:'manual'})}
 catch(e){return fail("Can't reach Spooltag.")}lastPath='';show([]);status(READY)});
document.addEventListener('visibilitychange',()=>{if(running)stayAwake()});

if(!('NDEFReader' in window)){
 $('scan-unsupported').textContent=window.isSecureContext?
  "This browser can't read tags inside a page. Use Chrome on an Android phone. Tapping tags the normal way still works.":
  'Reading tags inside a page needs https. Open Spooltag by its https address. Tapping tags the normal way still works.';
 $('scan-unsupported').hidden=false;
}else{
 $('scan-start').hidden=false;
 // Allowed before: start without a tap.
 if(navigator.permissions)navigator.permissions.query({name:'nfc'}).then(p=>{if(p.state==='granted')start()}).catch(()=>{});
}
})();
"""
