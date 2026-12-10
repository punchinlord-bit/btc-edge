/* data.js — FINANCIAL DATA ENGINE.
   Runs on its own timer, independent of every animation loop.
   This build has no live access (the artifact sandbox blocks outside connections), so it runs a
   clearly labelled SIMULATION of the official reference, Coinbase BTC-USD and a Kalshi 15-minute
   market. Swap `SimFeed` for real adapters (see HANDOFF.md); nothing visual reads anything else. */
(function(){
'use strict';
const BP=window.BP=window.BP||{};

const U=BP.u={
  clamp:(v,a,b)=>Math.max(a,Math.min(b,v)),
  lerp:(a,b,p)=>a+(b-a)*p,
  ease:p=>p<.5?2*p*p:1-Math.pow(-2*p+2,2)/2,
  gauss(){let u=0,v=0;while(!u)u=Math.random();while(!v)v=Math.random();return Math.sqrt(-2*Math.log(u))*Math.cos(2*Math.PI*v)},
  ncdf(x){const t=1/(1+.2316419*Math.abs(x)),d=.3989423*Math.exp(-x*x/2);const p=d*t*(.3193815+t*(-.3565638+t*(1.781478+t*(-1.821256+t*1.330274))));return x>0?1-p:p},
  usd(v,d=2){return v==null||!isFinite(v)?'—':'$'+v.toLocaleString('en-US',{minimumFractionDigits:d,maximumFractionDigits:d})},
  sgn(v,d=2){return v==null||!isFinite(v)?'—':(v>=0?'+':'−')+'$'+Math.abs(v).toLocaleString('en-US',{minimumFractionDigits:d,maximumFractionDigits:d})},
  mmss(s){s=Math.max(0,Math.ceil(s));return String(Math.floor(s/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0')},
  hms:t=>new Date(t).toLocaleTimeString([],{hour:'numeric',minute:'2-digit',second:'2-digit'}),
  hm:t=>new Date(t).toLocaleTimeString([],{hour:'numeric',minute:'2-digit'}),
  bs(arr,t){let lo=0,hi=arr.length;while(lo<hi){const m=(lo+hi)>>1;if(arr[m].t<t)lo=m+1;else hi=m}return lo}
};

const MKT=900000,SETTLE_DELAY=6000,KEEP=6*3600*1000;
const SIG=0.55/Math.sqrt(31536000);          // simulated volatility per √second (55% annualised)

const D=BP.data={
  source:'SIMULATION',
  ticks:[],          // {t, ref, cb}  one per second; null = feed had no value
  markets:[],        // Kalshi-style 15-minute contracts
  active:null,
  feed:{refStallUntil:0,cbDropUntil:0},
  speed:1,clock:{base:0,real:0},
  subs:[],
  now(){return this.clock.base+(performance.now()-this.clock.real)*this.speed},
  setSpeed(s){const n=this.now();this.clock.base=n;this.clock.real=performance.now();this.speed=s},
  jumpTo(t){this.clock.base=t;this.clock.real=performance.now()},
  on(f){this.subs.push(f)},
  emit(e,x){for(const f of this.subs){try{f(e,x)}catch(err){console.error(err)}}},
  lastRef(){for(let i=this.ticks.length-1;i>=0;i--)if(this.ticks[i].ref!=null)return this.ticks[i];return null},
  lastCb(){for(let i=this.ticks.length-1;i>=0;i--)if(this.ticks[i].cb!=null)return this.ticks[i];return null},
  marketAt(t){for(let i=this.markets.length-1;i>=0;i--){const m=this.markets[i];if(t>=m.open&&t<m.close)return m}return null}
};

/* ---- simulation internals (never visible to visuals except through ticks/markets) ---- */
const S={tr:0,basis:3,lastT:0,scn:null,trueHist:[]};

function ticker(close){
  const f=new Intl.DateTimeFormat('en-US',{timeZone:'America/New_York',year:'2-digit',month:'short',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}).formatToParts(new Date(close));
  const g=k=>(f.find(p=>p.type===k)||{}).value||'';
  return 'KXBTC15M-'+g('year')+g('month').toUpperCase()+g('day')+g('hour').replace('24','00')+g('minute');
}
function openMarket(t){
  const m={ticker:ticker(t+MKT),open:t,close:t+MKT,strike:Math.round(S.tr*100)/100,status:'open',settle:null,result:null,
    yesBid:49,yesAsk:51,noBid:49,noAsk:51,last:50,vol:0,settleAt:0};
  D.markets.push(m);D.active=m;if(D.markets.length>40)D.markets.shift();
  D.emit('open',m);
}
function quotes(m,t,ref){
  const rem=Math.max(1,(m.close-t)/1000),sd=ref*SIG*Math.sqrt(rem);
  const mid=U.clamp(U.ncdf((ref-m.strike)/sd)*100,1,99),spr=1+Math.floor(Math.random()*2);
  m.yesBid=U.clamp(Math.floor(mid-spr/2),1,98);m.yesAsk=U.clamp(m.yesBid+spr,2,99);
  m.noBid=100-m.yesAsk;m.noAsk=100-m.yesBid;
  if(Math.random()<.35){m.last=Math.round(mid);m.vol+=1+Math.floor(Math.random()*40)}
}
function genTick(t){
  let drift=0;const sc=S.scn,m=D.active;
  if(sc&&t<sc.until){
    const k=(t-sc.start)/(sc.until-sc.start);
    if(sc.kind==='bull')drift=S.tr*0.00011;
    else if(sc.kind==='bear')drift=-S.tr*0.00011;
    else if(sc.kind==='chop')drift=(m.strike-S.tr)*0.12;
    else if(sc.kind==='reversal')drift=(k<.45?1:-1.6)*S.tr*0.00012*(sc.dir||1);
  }else S.scn=null;
  const jump=Math.random()<.0015?(Math.random()<.5?-1:1)*S.tr*0.0006:0;
  S.tr=S.tr*Math.exp(SIG*U.gauss())+drift+jump;
  S.basis=S.basis*.97+.03*3+U.gauss()*1.4;
  const tr=Math.round(S.tr*100)/100,cb=Math.round((S.tr+S.basis)*100)/100;
  S.trueHist.push({t,v:tr});if(S.trueHist.length>200)S.trueHist.shift();
  const tick={t,ref:t<D.feed.refStallUntil?null:tr,cb:t<D.feed.cbDropUntil?null:cb};
  D.ticks.push(tick);
  while(D.ticks.length&&D.ticks[0].t<t-KEEP)D.ticks.shift();
  // contract lifecycle
  if(t>=m.close){
    m.status='closed';m.settleAt=m.close+SETTLE_DELAY;D.emit('close',m);
    openMarket(m.close);
  }
  for(const x of D.markets){
    if(x.status==='closed'&&t>=x.settleAt){
      const w=S.trueHist.filter(p=>p.t>=x.close-60000&&p.t<x.close);
      x.settle=Math.round(w.reduce((a,p)=>a+p.v,0)/Math.max(1,w.length)*100)/100;
      x.result=x.settle>=x.strike?'YES':'NO';x.status='settled';
      D.emit('settle',x);
    }
  }
  quotes(D.active,t,tr);
  D.emit('tick',tick);
}
function step(){
  let T=D.now();
  if(T-S.lastT>3600000){S.lastT=T-3600000}       // after a long sleep, catch up at most an hour
  while(S.lastT+1000<=T){S.lastT+=1000;genTick(S.lastT)}
}
D.scenario=function(kind){
  const t=D.now();
  if(kind==='stall'){D.feed.refStallUntil=t+22000;return}
  if(kind==='dropcb'){D.feed.cbDropUntil=t+25000;return}
  if(kind==='final'){const m=D.active;if(m.close-t>21000)D.jumpTo(m.close-20000);return}
  const dur={bull:26000,bear:26000,chop:40000,reversal:34000}[kind];
  S.scn={kind,start:t,until:t+dur,dir:S.tr>=D.active.strike?1:-1};
};
D.startSim=function(){
  D.source='SIMULATION';
  const now=Date.now();D.clock={base:now,real:performance.now()};
  const t0=Math.floor((now-52*60000)/1000)*1000;
  S.tr=98000+Math.random()*6000;S.lastT=Math.floor(t0/MKT)*MKT;
  D.ready=false;openMarket(S.lastT);
  step();D.ready=true;
  setInterval(step,100);
};

/* ---------------------------------------------------------------------------
 * LIVE FEED (the default). Replaces SimFeed with a read-only adapter over the
 * engine's Dead Reckoning API: GET /api/dead-reckoning/snapshot (1 s poll) and
 * GET /api/dead-reckoning/candles (5 s seed). Nothing is invented — every value
 * comes from the backend's own observations, and the backend labels its source
 * (official BRTI vs Coinbase proxy). The reference falls back to Coinbase only
 * via the existing battle.js proxy rule (opt-in), and silence is preserved:
 * when the reference feed has no value for >= 5 s, battle.js shows
 * "THE SEAS HAVE GONE SILENT" and stops market-driven events.
 * Dev Simulation stays available (``?sim=1``) and is clearly labelled.
 * ------------------------------------------------------------------------- */
const LIVE_SNAPSHOT_MS=1000, SEED_INTERVAL_S=5;
D.serverOffsetMs=0;   // serverClockMs - localClockMs (from snapshot.serverTime)

function drKey(){
  try{return (typeof localStorage!=='undefined'&&localStorage.getItem('btcApiKey'))||'btcmoney'}catch(e){return 'btcmoney'}
}
function finiteNum(v){const n=parseFloat(v);return Number.isFinite(n)?n:null}
function mapContract(c){
  // contract from /api/dead-reckoning/snapshot -> D.markets entry (same shape the
  // battle/chart engines already consume). status/result follow Kalshi's own phase.
  if(!c||!c.ticker||c.openTs==null||c.closeTs==null||c.strike==null)return null;
  const strike=finiteNum(c.strike);if(strike==null)return null;
  const phase=c.phase||'';
  const status=(phase==='SETTLED'||phase==='DETERMINED')?'settled':(phase==='OPEN'?'open':'closed');
  const result=(c.result==='yes'||c.result==='no')?c.result.toUpperCase():null;
  const pct=v=>v==null?null:finiteNum(v)*100;   // dollars (0..1) -> cents
  return{ticker:c.ticker,open:c.openTs,close:c.closeTs,strike:strike,status:status,result:result,
    settle:null,settleAt:0,yesBid:pct(c.yesBid),yesAsk:pct(c.yesAsk),noBid:pct(c.noBid),noAsk:pct(c.noAsk),
    last:pct(c.lastPrice),vol:finiteNum(c.volume)||0};
}
const STATUS_ORDER={open:0,closed:1,settled:2};
function upsertMarket(m){
  const ex=D.markets.find(x=>x.ticker===m.ticker);
  if(!ex){D.markets.push(m);if(D.markets.length>40)D.markets.shift();D.active=m;D.emit('open',m);return}
  const a=STATUS_ORDER[m.status]||0,b=STATUS_ORDER[ex.status]||0;
  if(a>b){
    if(b===0){ex.status='closed';D.emit('close',ex)}
    if(m.status==='settled'){ex.status='settled';ex.result=m.result;D.emit('settle',ex)}
  }
  if(ex.strike==null&&m.strike!=null)ex.strike=m.strike;
  ex.yesBid=m.yesBid;ex.yesAsk=m.yesAsk;ex.noBid=m.noBid;ex.noAsk=m.noAsk;ex.last=m.last;ex.vol=m.vol;
  D.active=ex;
}
D.applySnapshot=function(snap){
  if(!snap)return;
  if(snap.serverTime){D.serverOffsetMs=snap.serverTime-Date.now()}
  const now=D.now();
  const ref=snap.official&&snap.official.spot?finiteNum(snap.official.spot.value):null;
  const cb=snap.coinbase&&snap.coinbase.last?finiteNum(snap.coinbase.last.value):null;
  const last=D.ticks[D.ticks.length-1];
  if(!last||now-last.t>=900){                       // at most one 1 s observation per poll
    const tick={t:now,ref:ref,cb:cb};
    D.ticks.push(tick);
    while(D.ticks.length&&D.ticks[0].t<now-KEEP)D.ticks.shift();
    D.emit('tick',tick);
  }
  const m=mapContract(snap.contract);
  if(m)upsertMarket(m);
  D.ready=true;
};
/* Seed history from real 5 s candles (each bucket's close is a genuine observation). */
D.applyCandles=function(source,intervalS,candles){
  if(!candles||!candles.length)return;
  const key=source==='COINBASE'?'cb':'ref';
  const end=intervalS*1000;
  const nowMs=Date.now();
  const map=new Map();
  for(const x of D.ticks)map.set(x.t,{t:x.t,ref:x.ref,cb:x.cb});
  for(const k of candles){
    const v=finiteNum(k.close);if(v==null)continue;
    let t=(k.time*1000)+end;
    if(t>nowMs)t=nowMs;   // current (incomplete) bucket -> clamp to now, never a future tick
    const e=map.get(t)||{t:t,ref:null,cb:null};
    e[key]=v;map.set(t,e);
  }
  D.ticks=[...map.values()].sort((a,b)=>a.t-b.t);
};
async function drFetch(path){
  const r=await fetch(path,{headers:{'X-API-Key':drKey(),'Cache-Control':'no-store'},cache:'no-store'});
  if(!r.ok)throw new Error('HTTP '+r.status);
  return r.json();
}
D.startLive=function(){
  D.source='LIVE';
  const now=Date.now();D.clock={base:now,real:performance.now()};D.ready=false;
  (async()=>{
    try{
      const snap=await drFetch('/api/dead-reckoning/snapshot');
      D.applySnapshot(snap);
      const c=snap.contract;
      if(c&&c.openTs!=null){
        const since=Math.floor((c.openTs-3600000)/1000);
        const [brti,cb]=await Promise.all([
          drFetch('/api/dead-reckoning/candles?source=BRTI&interval='+SEED_INTERVAL_S+'&since='+since),
          drFetch('/api/dead-reckoning/candles?source=COINBASE&interval='+SEED_INTERVAL_S+'&since='+since)
        ]);
        D.applyCandles('BRTI',SEED_INTERVAL_S,brti&&brti.candles);
        D.applyCandles('COINBASE',SEED_INTERVAL_S,cb&&cb.candles);
      }
    }catch(e){/* streaming still starts; battle shows SILENT until a value lands */}
    setInterval(async()=>{try{D.applySnapshot(await drFetch('/api/dead-reckoning/snapshot'))}catch(e){}},LIVE_SNAPSHOT_MS);
  })();
};
D.start=function(){
  if(BP.sim===true||typeof fetch==='undefined')D.startSim();else D.startLive();
};
})();
