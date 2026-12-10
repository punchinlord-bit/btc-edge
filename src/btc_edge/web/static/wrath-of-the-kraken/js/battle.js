/* battle.js — BATTLE STATE ENGINE.
   Reads market context, never writes to it. Turns price-vs-strike, volatility, momentum and contract
   lifecycle into a stable cinematic state with hysteresis, minimum durations and event cooldowns. */
(function(){
'use strict';
const BP=window.BP,U=BP.u,D=BP.data;

const bus=BP.bus={subs:[],on(f){this.subs.push(f)},emit(e,x){for(const f of this.subs){try{f(e,x)}catch(err){console.error(err)}}}};

/* ---------- market context: live feed or Battle Chronicle replay ---------- */
const R=BP.replay={active:false,market:null,ticks:[],t:0,speed:1,playing:true,ended:false};
BP.ctx=function(){
  if(R.active)return{mode:'replay',now:R.t,market:R.market,ticks:R.ticks,markets:[R.market]};
  return{mode:'live',now:D.now(),market:D.active,ticks:D.ticks,markets:D.markets};
};
BP.lastAt=function(ticks,now,key){
  let i=Math.min(ticks.length-1,U.bs(ticks,now+1)-1);
  for(;i>=0;i--)if(ticks[i][key]!=null)return ticks[i];
  return null;
};

const LABEL={CALM:'THE BEAST AWAKENS',EVEN:'THE BATTLE IS EVEN',PEARL:'THE PEARL HOLDS THE LINE',PEARL2:'THE PEARL COMMANDS THE SEAS',
  KRAKEN:'THE KRAKEN TIGHTENS ITS GRIP',KRAKEN2:'THE BEAST COMMANDS THE DEEP',RECKON:'THE FINAL RECKONING AWAITS',
  WIN:'THE BLACK PEARL CLAIMS VICTORY',LOSS:'THE KRAKEN CLAIMS THIS BATTLE',SILENT:'THE SEAS HAVE GONE SILENT — REFERENCE FEED STALE'};
const LEVEL_STATE={'-2':'KRAKEN2','-1':'KRAKEN','0':'EVEN','1':'PEARL','2':'PEARL2'};

const B=BP.battle={
  LABEL,state:'CALM',label:LABEL.CALM,level:0,levelSince:0,
  price:null,src:'ref',proxy:false,silent:false,refAge:0,cbAge:0,
  dist:0,z:0,mom:0,sig1:0,sig60:0,remaining:900,tension:0,finalStand:false,
  pending:null,seq:null,cool:{},lastSide:0,sideFlipAt:0,
  cfg:{band:1,dom:1,proxy:true},
  reset(){this.state='CALM';this.label=LABEL.CALM;this.level=0;this.levelSince=performance.now();this.seq=null;this.pending=null;this.cool={};this.lastSide=0;bus.emit('reset')}
};

function stats(ticks,now,key){
  // 1-second returns over the last 120 s, in dollars
  const i1=U.bs(ticks,now+1),i0=U.bs(ticks,now-120000);
  const v=[];for(let i=i0;i<i1;i++)if(ticks[i][key]!=null)v.push(ticks[i][key]);
  if(v.length<5)return{sig1:0,mom:0,n:v.length};
  let s=0,s2=0,n=0;for(let i=1;i<v.length;i++){const d=v[i]-v[i-1];s+=d;s2+=d*d;n++}
  const sig1=Math.sqrt(Math.max(0,s2/n-(s/n)*(s/n)));
  const k=Math.min(10,v.length-1),mom=v[v.length-1]-v[v.length-1-k];
  return{sig1,mom,n:v.length,k};
}
function cool(name,ms){const t=performance.now();if((B.cool[name]||0)>t)return false;B.cool[name]=t+ms;return true}

B.compute=function(){
  const c=BP.ctx(),m=c.market,rt=performance.now();
  if(!m)return;
  const lr=BP.lastAt(c.ticks,c.now,'ref'),lc=BP.lastAt(c.ticks,c.now,'cb');
  B.refAge=lr?(c.now-lr.t)/1000:Infinity;B.cbAge=lc?(c.now-lc.t)/1000:Infinity;
  const refOk=B.refAge<5,cbOk=B.cbAge<5;
  B.proxy=!refOk&&cbOk&&B.cfg.proxy;B.silent=!refOk&&!B.proxy;
  const key=B.proxy?'cb':'ref',last=B.proxy?lc:lr;
  B.src=key;B.price=last?last[key]:null;
  B.remaining=Math.max(0,(m.close-c.now)/1000);
  B.tension=B.remaining<=15?1:B.remaining<=60?.7:B.remaining<=180?.4:0;
  B.finalStand=m.status==='open'&&B.remaining<=15&&B.remaining>0;
  if(B.price==null)return setState('SILENT');
  const st=stats(c.ticks,c.now,key);
  const floor=B.price*0.00004;
  B.sig1=Math.max(st.sig1,floor/Math.sqrt(60));
  B.sig60=Math.max(B.sig1*Math.sqrt(60),floor);
  B.dist=B.price-m.strike;B.z=B.dist/B.sig60;
  B.mom=st.k?st.mom/(B.sig1*Math.sqrt(st.k)):0;

  // settlement sequences outrank everything
  if(B.seq){if(rt<B.seq.until)return setState(B.seq.kind);B.seq=null;bus.emit('reset')}
  if(B.pending){
    if(B.pending.m.status==='settled'){finish(B.pending.m);B.pending=null;return setState(B.seq.kind)}
    if(rt-B.pending.since<25000)return setState('RECKON');
    bus.emit('toast','Earlier battle '+B.pending.m.ticker+' still awaiting settlement — see the Battle Chronicle.');B.pending=null;
  }
  if(B.silent)return setState('SILENT');

  // hysteresis on volatility-adjusted distance
  const th1=0.6*B.cfg.band,th2=2.2*B.cfg.dom,h=0.15,a=Math.abs(B.z),s=Math.sign(B.z)||1;
  let lv=a>=th2+h?2:a>=th1+h?1:0;lv*=s;
  const cur=B.level;
  if(cur!==0&&Math.sign(cur)===s){
    if(Math.abs(cur)===2&&a>=th2-h)lv=cur;
    else if(Math.abs(lv)<1&&a>=th1-h)lv=s;
  }
  if(lv!==cur&&rt-B.levelSince>=4000){B.level=lv;B.levelSince=rt}

  // market-driven events (cooldowns + dedup)
  const side=B.dist>=0?1:-1;
  if(B.lastSide&&side!==B.lastSide)B.sideFlipAt=rt;
  B.lastSide=side;
  if(B.mom>1.9&&cool('volley',4500))bus.emit('volley',{strength:Math.min(3,B.mom/1.9)});
  if(B.mom<-1.9&&cool('attack',4500))bus.emit('attack',{strength:Math.min(3,-B.mom/1.9)});
  if(rt-B.sideFlipAt<1500&&a>=0.5&&cool('reversal',8000))bus.emit('reversal',{dir:side});

  const age=(c.now-m.open)/1000;
  let state=LEVEL_STATE[String(B.level)];
  if(B.level===0&&age<75)state='CALM';
  setState(state);
};
function finish(m){
  B.seq={kind:m.result==='YES'?'WIN':'LOSS',until:performance.now()+9000,m};
  bus.emit(m.result==='YES'?'win':'loss',m);
}
function setState(s){
  if(s!==B.state){const prev=B.state;B.state=s;B.label=LABEL[s];bus.emit('state',{from:prev,to:s})}
}

/* lifecycle from the live feed */
D.on((e,m)=>{
  if(R.active||!D.ready)return;
  if(e==='close')B.pending={m,since:performance.now()};
  if(e==='open')bus.emit('open',m);
});

/* replay clock */
let lastRT=performance.now();
function tickReplay(){
  const rt=performance.now(),dt=rt-lastRT;lastRT=rt;
  if(!R.active||!R.playing||R.ended)return;
  R.t+=dt*R.speed;
  const end=R.market.close;
  if(R.t>=end){R.t=end;R.ended=true;B.seq={kind:R.market.result==='YES'?'WIN':'LOSS',until:performance.now()+9000,m:R.market};bus.emit(R.market.result==='YES'?'win':'loss',R.market)}
}
BP.startReplay=function(m){
  const i0=U.bs(D.ticks,m.open-60000),i1=U.bs(D.ticks,m.close+1);
  R.ticks=D.ticks.slice(i0,i1).map(x=>({...x}));R.market={...m};R.t=m.open;R.speed=1;R.playing=true;R.ended=false;R.active=true;
  B.reset();bus.emit('replay',true);
};
BP.stopReplay=function(){R.active=false;B.reset();bus.emit('replay',false)};

setInterval(()=>{tickReplay();B.compute()},200);
})();
