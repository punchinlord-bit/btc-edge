/* panel.js — compact, resizable embed: scene + chart only. */
(function(){
'use strict';
const BP=window.BP,U=BP.u,B=BP.battle,D=BP.data,CH=BP.chart,R=BP.replay;
const $=id=>document.getElementById(id),panel=$('panel');
const press=(id,v)=>$(id).setAttribute('aria-pressed',String(!!v));

/* chart tools */
$('t-line').onclick=()=>{CH.type='line';press('t-line',1);press('t-candle',0);$('t-iv').disabled=true;CH.dirty=true};
$('t-candle').onclick=()=>{CH.type='candle';press('t-line',0);press('t-candle',1);$('t-iv').disabled=false;CH.dirty=true};
$('t-iv').onchange=e=>{CH.iv=+e.target.value;CH.dirty=true};
$('t-contract').onclick=()=>{CH.setView('contract');press('t-contract',1);press('t-history',0)};
$('t-history').onclick=()=>{CH.setView('history');press('t-contract',0);press('t-history',1)};
$('t-cb').onclick=()=>{CH.showCb=!CH.showCb;press('t-cb',CH.showCb);CH.dirty=true};
$('t-flow').onclick=()=>{CH.flow=!CH.flow;press('t-flow',CH.flow);CH.relayout()};
$('t-lock').onclick=()=>{const v=CH.scale!=='locked';CH.setLocked(v);press('t-lock',v)};
$('t-reset').onclick=()=>{CH.reset();press('t-lock',0)};

/* draggable divider (remembered per viewer) */
const sp=$('split');let drag=null;
function setSplit(px){const h=panel.clientHeight;px=U.clamp(px,70,h-130);const pct=px/h*100;panel.style.setProperty('--split',pct.toFixed(2)+'%');try{localStorage.setItem('wotk-split',pct.toFixed(2))}catch(e){}}
sp.addEventListener('pointerdown',e=>{drag={y:e.clientY,h:$('scene').getBoundingClientRect().height};sp.setPointerCapture(e.pointerId)});
sp.addEventListener('pointermove',e=>{if(drag)setSplit(drag.h+e.clientY-drag.y)});
sp.addEventListener('pointerup',()=>drag=null);
sp.addEventListener('dblclick',()=>setSplit(panel.clientHeight*.56));
sp.addEventListener('keydown',e=>{const h=$('scene').getBoundingClientRect().height;if(e.key==='ArrowUp'){setSplit(h-20);e.preventDefault()}if(e.key==='ArrowDown'){setSplit(h+20);e.preventDefault()}});
try{const s=localStorage.getItem('wotk-split');if(s)panel.style.setProperty('--split',s+'%')}catch(e){}

/* compact readout */
const PEARL=['PEARL','PEARL2','WIN'],KRAK=['KRAKEN','KRAKEN2','LOSS'];
function update(){
  const c=BP.ctx(),m=c.market;if(!m)return;
  const lr=BP.lastAt(c.ticks,c.now,'ref'),lc=BP.lastAt(c.ticks,c.now,'cb'),stale=B.refAge>=5;
  $('h-ref').textContent=lr?U.usd(lr.ref):'—';$('h-ref').style.color=stale?'#f0c674':'';
  $('h-line').textContent=U.usd(m.strike);
  const p=B.proxy?(lc?lc.cb:null):(stale?null:(lr?lr.ref:null)),d=p!=null?p-m.strike:null;
  const hd=$('h-dist');hd.textContent=d==null?'—':U.sgn(d)+(d>=0?' above':' below');hd.className=d==null?'':d>=0?'up':'dn';
  const rem=Math.max(0,(m.close-c.now)/1000);$('h-clock').textContent=B.state==='RECKON'?'settling':U.mmss(rem);
  const s=$('state');s.textContent=B.label;s.className='st '+(B.state==='SILENT'?'warn':PEARL.includes(B.state)?'pearl':KRAK.includes(B.state)?'kraken':'neutral');
  $('c-fs').hidden=!B.finalStand;$('c-px').hidden=!B.proxy;$('c-rp').hidden=!R.active;$('c-sim').hidden=D.source!=='SIMULATION';
}
setInterval(update,200);D.on(e=>{if(e==='tick'&&D.ready)update()});
D.start();update();
})();
