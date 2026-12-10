/* ui.js — instruments, controls, drawers, Battle Chronicle replay. */
(function(){
'use strict';
const BP=window.BP,U=BP.u,B=BP.battle,D=BP.data,bus=BP.bus,CH=BP.chart,R=BP.replay;
const $=id=>document.getElementById(id),app=$('app');

/* ---- modes ---- */
function setMode(m){app.className='mode-'+m;document.querySelectorAll('[data-mode]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.mode===m)));BP.scene.setVisible(m!=='pure');try{localStorage.setItem('wotk-mode',m)}catch(e){}}
document.querySelectorAll('[data-mode]').forEach(b=>b.onclick=()=>setMode(b.dataset.mode));

/* ---- drawers ---- */
function drawer(id,open){const d=$(id);d.hidden=!open;$('btn-'+(id==='orders'?'orders':'chron')).setAttribute('aria-expanded',String(open));if(open&&id==='chron')renderChron()}
$('btn-orders').onclick=()=>drawer('orders',$('orders').hidden);
$('btn-chron').onclick=()=>drawer('chron',$('chron').hidden);
document.querySelectorAll('[data-close]').forEach(b=>b.onclick=()=>drawer(b.dataset.close,false));
addEventListener('keydown',e=>{if(e.key==='Escape'){drawer('orders',false);drawer('chron',false)}
  if(e.target.closest('input,select,textarea'))return;
  if(e.key==='1')setMode('cinematic');if(e.key==='2')setMode('tactical');if(e.key==='3')setMode('pure');if(e.key==='r')CH.reset()});

/* ---- chart tools ---- */
const press=(id,v)=>$(id).setAttribute('aria-pressed',String(v));
$('t-line').onclick=()=>{CH.type='line';press('t-line',1);press('t-candle',0);$('t-iv').disabled=true;CH.dirty=true};
$('t-candle').onclick=()=>{CH.type='candle';press('t-line',0);press('t-candle',1);$('t-iv').disabled=false;CH.dirty=true};
$('t-iv').onchange=e=>{CH.iv=+e.target.value;if(CH.iv===900&&CH.view==='contract'){CH.setView('history');press('t-contract',0);press('t-history',1)}CH.dirty=true};
$('t-contract').onclick=()=>{CH.setView('contract');press('t-contract',1);press('t-history',0);$('t-live').hidden=true};
$('t-history').onclick=()=>{CH.setView('history');press('t-contract',0);press('t-history',1);$('t-live').hidden=true};
$('t-live').onclick=()=>{CH.live();$('t-live').hidden=true};
bus.on(e=>{if(e==='chartview')$('t-live').hidden=!CH.custom});
$('t-ref').onclick=()=>{CH.showRef=!CH.showRef;press('t-ref',CH.showRef);CH.dirty=true};
$('t-cb').onclick=()=>{CH.showCb=!CH.showCb;press('t-cb',CH.showCb);CH.dirty=true};
$('t-lock').onclick=()=>{const v=CH.scale!=='locked';CH.setLocked(v);press('t-lock',v)};
$('t-zin').onclick=()=>CH.zoomY(1/1.25);$('t-zout').onclick=()=>CH.zoomY(1.25);
$('t-reset').onclick=()=>{CH.reset();press('t-lock',0);$('t-live').hidden=true};
$('t-full').onclick=()=>{const el=$('chartwrap');try{if(document.fullscreenElement)document.exitFullscreen();else el.requestFullscreen().catch(()=>toast('Fullscreen is not allowed here.'))}catch(e){toast('Fullscreen is not allowed here.')}};

/* ---- orders ---- */
$('snd').onclick=()=>{const v=!BP.audio.on;BP.audio.setOn(v);press('snd',v);$('snd').textContent=v?'Sound on':'Enable sound'};
['master','amb','fx','set'].forEach(k=>$('v-'+k).oninput=e=>BP.audio.setVol(k,+e.target.value));
$('q').onchange=e=>BP.scene.setQuality(e.target.value);
$('band').oninput=e=>B.cfg.band=+e.target.value;$('dom').oninput=e=>B.cfg.dom=+e.target.value;
$('proxy').onchange=e=>B.cfg.proxy=e.target.checked;
document.querySelectorAll('[data-scn]').forEach(b=>b.onclick=()=>{if(R.active){toast('Exit the replay to use the simulator.');return}D.scenario(b.dataset.scn);toast('Simulation: '+b.textContent)});
$('speed').onchange=e=>D.setSpeed(+e.target.value);

/* ---- toast ---- */
let tt=0;function toast(m){const t=$('toast');t.textContent=m;t.hidden=false;clearTimeout(tt);tt=setTimeout(()=>t.hidden=true,6000)}
bus.on((e,x)=>{if(e==='toast')toast(x)});
D.on((e,m)=>{if(!D.ready)return;if(e==='settle'&&!R.active)toast('The Final Reckoning: '+m.ticker+' settled '+m.result+(D.source==='SIMULATION'?' (simulated)':'')+'.');if((e==='settle'||e==='open')&&!$('chron').hidden)renderChron()});

/* ---- Battle Chronicle ---- */
function renderChron(){
  const ul=$('chron-list');ul.textContent='';
  [...D.markets].reverse().forEach(m=>{
    const li=document.createElement('li');
    const a=document.createElement('div');
    const tk=document.createElement('div');tk.className='tk';tk.textContent=m.ticker;
    const meta=document.createElement('div');meta.className='meta';
    meta.textContent=U.hm(m.open)+'–'+U.hm(m.close)+' · line '+U.usd(m.strike)+(m.settle!=null?' · settled '+U.usd(m.settle):'');
    a.append(tk,meta);
    const b=document.createElement('div');b.style.display='flex';b.style.gap='6px';b.style.alignItems='center';
    const r=document.createElement('span');r.className='res '+(m.result||'pend');r.textContent=m.result||(m.status==='open'?'LIVE':'PENDING');b.append(r);
    if(m.status==='settled'){const btn=document.createElement('button');btn.textContent='Replay';btn.onclick=()=>{BP.startReplay(m);drawer('chron',false)};b.append(btn)}
    li.append(a,b);ul.append(li);
  });
}
bus.on((e,on)=>{if(e!=='replay')return;
  $('replaybar').hidden=!on;$('badge').className='badge '+(on?'replay':(D.source==='LIVE'?'live':'sim'));$('badge').textContent=on?'REPLAY · NOT LIVE':(D.source==='LIVE'?'LIVE · DEAD RECKONING':'SIMULATION · NOT LIVE');
  if(on){$('rp-tk').textContent=R.market.ticker;$('rp-play').textContent='Pause'}});
$('rp-play').onclick=()=>{if(R.ended){R.t=R.market.open;R.ended=false;R.playing=true;B.reset()}else R.playing=!R.playing;$('rp-play').textContent=R.playing?'Pause':'Play'};
document.querySelectorAll('[data-rs]').forEach(b=>b.onclick=()=>{R.speed=+b.dataset.rs;document.querySelectorAll('[data-rs]').forEach(x=>x.setAttribute('aria-pressed',String(x===b)))});
$('rp-scrub').oninput=e=>{const m=R.market;R.t=m.open+(m.close-m.open)*e.target.value/1000;R.ended=false;B.seq=null;CH.dirty=true};
$('rp-exit').onclick=()=>BP.stopReplay();

/* ---- instruments ---- */
const clockCv=$('clock-cv'),cc=clockCv.getContext('2d');
function drawClock(rem){
  const s=104,c=cc;c.clearRect(0,0,s,s);const cx=52,cy=52;
  const g=c.createRadialGradient(cx-10,cy-10,6,cx,cy,50);g.addColorStop(0,'#3a2e18');g.addColorStop(1,'#0b0f14');c.fillStyle=g;c.beginPath();c.arc(cx,cy,48,0,7);c.fill();
  c.strokeStyle='#c5a46d';c.lineWidth=3;c.beginPath();c.arc(cx,cy,48,0,7);c.stroke();
  for(let i=0;i<60;i++){const a=i/60*Math.PI*2-Math.PI/2,r1=i%5?40:36;c.strokeStyle=i%5?'rgba(197,164,109,.45)':'#e9cf8a';c.lineWidth=i%5?1:2;c.beginPath();c.moveTo(cx+Math.cos(a)*r1,cy+Math.sin(a)*r1);c.lineTo(cx+Math.cos(a)*44,cy+Math.sin(a)*44);c.stroke()}
  const f=U.clamp(rem/900,0,1);c.strokeStyle=rem<=60?'#ff8a98':'#36D6B5';c.lineWidth=5;c.beginPath();c.arc(cx,cy,30,-Math.PI/2,-Math.PI/2+f*Math.PI*2);c.stroke();
  const a=-Math.PI/2+f*Math.PI*2;c.strokeStyle='#e9cf8a';c.lineWidth=2;c.beginPath();c.moveTo(cx,cy);c.lineTo(cx+Math.cos(a)*24,cy+Math.sin(a)*24);c.stroke();
  c.fillStyle='#e9cf8a';c.beginPath();c.arc(cx,cy,4,0,7);c.fill();
}
const advCv=$('adv-cv'),ac=advCv.getContext('2d');
function drawAdv(z,active){
  const r=advCv.getBoundingClientRect(),dpr=Math.min(2,devicePixelRatio||1);if(advCv.width!==Math.round(r.width*dpr)){advCv.width=Math.round(r.width*dpr);advCv.height=Math.round(r.height*dpr)}
  const W=r.width,H=r.height,c=ac;c.setTransform(dpr,0,0,dpr,0,0);c.clearRect(0,0,W,H);
  const x0=26,x1=W-26,cx=(x0+x1)/2,y=H/2;
  const g=c.createLinearGradient(x0,0,x1,0);g.addColorStop(0,'rgba(54,214,181,.25)');g.addColorStop(.5,'rgba(10,16,24,1)');g.addColorStop(1,'rgba(168,50,70,.3)');
  c.fillStyle=g;c.fillRect(x0,y-7,x1-x0,14);c.strokeStyle='#c5a46d';c.lineWidth=1.2;c.strokeRect(x0+.5,y-7.5,x1-x0-1,15);
  for(let i=-12;i<=12;i++){const x=cx+i/12*(x1-x0)/2;c.strokeStyle=i%4?'rgba(197,164,109,.35)':'rgba(233,207,138,.8)';c.lineWidth=1;c.beginPath();c.moveTo(x,y-7);c.lineTo(x,y-(i%4?3:0));c.stroke()}
  c.fillStyle='#e9cf8a';c.fillRect(cx-1,y-11,2,22);
  // emblems
  c.fillStyle='#e9cf8a';c.beginPath();c.moveTo(4,y+5);c.lineTo(20,y+5);c.lineTo(17,y+9);c.lineTo(7,y+9);c.closePath();c.fill();c.fillRect(11,y-9,1.5,14);c.beginPath();c.moveTo(12.5,y-9);c.lineTo(19,y-2);c.lineTo(12.5,y-1);c.fill();
  c.strokeStyle='#ff8a98';c.lineWidth=2.5;c.lineCap='round';c.beginPath();c.moveTo(W-6,y+9);c.bezierCurveTo(W-24,y+6,W-6,y-12,W-18,y-8);c.stroke();
  if(active){const p=U.clamp(-z/3,-1,1),px=cx+p*(x1-x0)/2;
    c.fillStyle=z>=0?'rgba(54,214,181,.35)':'rgba(168,50,70,.4)';c.fillRect(Math.min(cx,px),y-5,Math.abs(px-cx),10);
    c.fillStyle='#fff0c2';c.strokeStyle='#3a2a14';c.lineWidth=1;c.beginPath();c.moveTo(px,y+1);c.lineTo(px-7,y-13);c.lineTo(px+7,y-13);c.closePath();c.fill();c.stroke();
    c.beginPath();c.moveTo(px,y-1);c.lineTo(px-7,y+13);c.lineTo(px+7,y+13);c.closePath();c.fill();c.stroke()}
}
const PEARL=['PEARL','PEARL2','WIN'],KRAK=['KRAKEN','KRAKEN2','LOSS'];
function update(){
  const c=BP.ctx(),m=c.market;if(!m)return;
  const lr=BP.lastAt(c.ticks,c.now,'ref'),lc=BP.lastAt(c.ticks,c.now,'cb');
  const stale=B.refAge>=5;
  $('s-ref').textContent=lr?U.usd(lr.ref):'—';$('s-ref').style.color=stale?'#f0c674':'';
  $('s-ref-sub').textContent=stale?'REFERENCE FEED STALE · last valid '+(isFinite(B.refAge)?Math.round(B.refAge)+' s ago':'—'):(c.mode==='replay'?'Replay of stored reference':(D.source==='LIVE'?'CF Benchmarks BRTI via Kalshi':'Simulated reference · BRTI not connected'));
  $('s-strike').textContent=U.usd(m.strike);$('s-strike-sub').textContent=m.ticker+(c.mode==='replay'?' · replay':(D.source==='LIVE'?' · KXBTC15M':' · sim'));
  const p=B.proxy?(lc?lc.cb:null):(stale?null:(lr?lr.ref:null)),dist=p!=null?p-m.strike:null;
  const dv=$('s-dist');dv.textContent=dist==null?'—':U.sgn(dist);dv.className='v '+(dist==null?'':dist>=0?'up':'dn');
  $('s-dist-sub').textContent=dist==null?'—':(dist>=0?'ABOVE STRIKE':'BELOW STRIKE')+(B.proxy?' · proxy (Coinbase)':'');
  const rem=Math.max(0,(m.close-c.now)/1000);$('s-clock').textContent=U.mmss(rem);$('s-clock').style.color=rem<=60&&m.status==='open'?'#ff8a98':'';
  $('s-clock-sub').textContent=B.state==='RECKON'?'Closed · settlement pending':'Closes '+U.hm(m.close);
  drawClock(rem);
  $('s-sig').textContent=U.usd(B.sig60,0);$('s-mom').textContent=(B.mom>=0?'+':'')+B.mom.toFixed(2)+'σ';$('s-z').textContent=(B.z>=0?'+':'')+B.z.toFixed(2)+'σ';
  $('s-basis').textContent=lr&&lc?U.sgn(lc.cb-lr.ref):'—';$('s-fps').textContent=BP.scene.fps();$('s-q').textContent=['low','medium','high'][BP.scene.quality()]+' quality';
  // banner
  const bn=$('banner');bn.textContent=B.label;bn.className='st '+(B.state==='SILENT'?'warn':PEARL.includes(B.state)?'pearl':KRAK.includes(B.state)?'kraken':'neutral');
  $('finalstand').hidden=!B.finalStand;$('proxyflag').hidden=!B.proxy;
  const act=BP.scene.activity();$('cap-pearl').textContent=act.pearl;$('cap-kraken').textContent=act.kraken;
  // advantage instrument: exact price position, independent of the cinematic state
  const as=$('adv-state'),ad=$('adv-dist');
  if(dist==null){as.textContent='NO VALID PRICE';ad.textContent='—';drawAdv(0,false)}
  else{const band=Math.abs(B.z)<0.6*B.cfg.band;as.textContent=band?'MARKET CONTESTED':dist>=0?'BLACK PEARL ADVANTAGE':'KRAKEN ADVANTAGE';as.style.color=band?'var(--silver)':dist>=0?'var(--gold2)':'#ff8a98';
    ad.textContent=U.sgn(dist)+(dist>=0?' ABOVE STRIKE':' BELOW STRIKE');ad.className=dist>=0?'up':'dn';drawAdv(B.z,true)}
  // contract strip
  const cm=c.mode==='replay'?null:D.active;
  $('f-yes').textContent=cm?cm.yesBid+'¢ / '+cm.yesAsk+'¢':'— (replay)';$('f-no').textContent=cm?cm.noBid+'¢ / '+cm.noAsk+'¢':'—';
  $('f-last').textContent=cm?cm.last+'¢ · '+cm.vol.toLocaleString()+' contracts':'—';
  const dot=(ok,txt)=>'<span class="dot" style="background:'+(ok?'#36D6B5':'#e0687c')+'"></span>'+txt;
  $('f-feed').innerHTML=dot(B.refAge<5,'Ref '+(isFinite(B.refAge)?B.refAge.toFixed(0)+'s':'—'))+' &nbsp;'+dot(B.cbAge<5,'Trail '+(isFinite(B.cbAge)?B.cbAge.toFixed(0)+'s':'off'));
  $('f-ticker').textContent=m.ticker;
  $('f-status').textContent=c.mode==='replay'?'Replay — '+(R.ended?'settled '+m.result:'in progress'):(m.status==='open'?'Open':(m.status==='settled'?'Settled '+(m.result||''):'Closed'))+(D.speed>1?' · sim '+D.speed+'×':'');
  if(R.active){$('rp-scrub').value=Math.round((R.t-R.market.open)/(R.market.close-R.market.open)*1000);$('rp-time').textContent=U.hms(R.t);$('rp-play').textContent=R.ended?'Replay again':R.playing?'Pause':'Play'}
}
setInterval(update,200);
D.on(e=>{if(e==='tick'&&D.ready)update()});

try{const m=localStorage.getItem('wotk-mode');if(m)setMode(m)}catch(e){}
D.start();
update();
})();
