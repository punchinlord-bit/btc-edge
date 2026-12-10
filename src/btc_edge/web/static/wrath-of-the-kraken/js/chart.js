/* chart.js — THE FINANCIAL INSTRUMENT. Own draw loop, draws raw observations only (no smoothing),
   strike-centred vertical scale that only expands (with easing of the axis, never of the data). */
(function(){
'use strict';
const BP=window.BP,U=BP.u,B=BP.battle;
const cv=document.getElementById('chart-cv'),ctx=cv.getContext('2d'),tip=document.getElementById('xhair');
const C={gold:'#C5A46D',teal:'#36D6B5',crim:'#A83246',text:'#F1F3F4',ghost:'rgba(150,205,255,.9)',dim:'#7f8d96',grid:'rgba(186,201,214,.07)'};
const st=BP.chart={type:'line',iv:15,view:'contract',custom:false,t0:0,t1:0,scale:'auto',manual:false,R:0,Rt:0,key:null,
  showRef:true,showCb:true,flow:true,cross:null,dirty:true,drag:null};
let W=0,H=0,DPR=1,L={};
const AX=94;

function layout(){const r=cv.getBoundingClientRect();W=Math.max(1,r.width);H=Math.max(1,r.height);DPR=Math.min(2,devicePixelRatio||1);cv.width=Math.round(W*DPR);cv.height=Math.round(H*DPR);
  const fh=st.flow?Math.round(U.clamp((H-34)*.2,30,90)):0;
  L={x0:8,x1:W-AX,y0:10,y1:H-24-(fh?fh+8:0),fy0:H-24-fh,fy1:H-24,fh};st.dirty=true}
function mkAt(c,t){for(let i=c.markets.length-1;i>=0;i--){const m=c.markets[i];if(t>=m.open&&t<m.close)return m}return null}
/* flow strip: every observation's distance to its own contract's line, same clock as the price pane */
function drawFlow(c){
  if(!L.fh)return;const y0=L.fy0,y1=L.fy1,mid=Math.round((y0+y1)/2)+.5,bw=3;
  ctx.fillStyle='#060c13';ctx.fillRect(L.x0,y0,L.x1-L.x0,y1-y0);
  const i0=U.bs(c.ticks,st.t0),i1=U.bs(c.ticks,Math.min(st.t1,c.now)+1),cols=new Map();
  for(let i=i0;i<i1;i++){const k=c.ticks[i];if(k.ref==null)continue;const m=mkAt(c,k.t);if(!m)continue;const x=Math.floor((xOf(k.t)-L.x0)/bw);if(x<0)continue;cols.set(x,k.ref-m.strike)}
  let mx=1;cols.forEach(v=>mx=Math.max(mx,Math.abs(v)));
  const hh=(y1-y0)/2-3;
  cols.forEach((v,x)=>{const h=v/mx*hh;ctx.fillStyle=v>=0?'rgba(54,214,181,.75)':'rgba(208,86,107,.8)';ctx.fillRect(L.x0+x*bw,v>=0?mid-h:mid,bw-1,Math.abs(h))});
  ctx.strokeStyle='rgba(197,164,109,.7)';ctx.lineWidth=1;ctx.beginPath();ctx.moveTo(L.x0,mid);ctx.lineTo(L.x1,mid);ctx.stroke();
  ctx.strokeStyle='rgba(197,164,109,.2)';ctx.strokeRect(L.x0+.5,y0+.5,L.x1-L.x0-1,y1-y0-1);
  ctx.font='700 9.5px Cinzel,Georgia,serif';ctx.fillStyle='#C5A46D';ctx.textAlign='left';ctx.textBaseline='top';ctx.fillText('DISTANCE TO THE LINE',L.x0+6,y0+3);
  ctx.font='600 10px Inter,system-ui,sans-serif';ctx.fillStyle='#7f8d96';ctx.textBaseline='middle';
  ctx.fillText('+'+U.usd(mx,0),L.x1+8,y0+7);ctx.fillText('−'+U.usd(mx,0),L.x1+8,y1-7);ctx.fillStyle='#C5A46D';ctx.fillText('line',L.x1+8,mid);
  const xn=xOf(c.now);if(xn>L.x0&&xn<L.x1){ctx.strokeStyle='rgba(241,243,244,.25)';ctx.setLineDash([2,3]);ctx.beginPath();ctx.moveTo(xn,y0);ctx.lineTo(xn,y1);ctx.stroke();ctx.setLineDash([])}
  if(st.cross&&st.cross.x<=L.x1){ctx.strokeStyle='rgba(197,164,109,.55)';ctx.setLineDash([4,3]);ctx.beginPath();ctx.moveTo(st.cross.x+.5,y0);ctx.lineTo(st.cross.x+.5,y1);ctx.stroke();ctx.setLineDash([])}
}
const xOf=t=>L.x0+(t-st.t0)/(st.t1-st.t0)*(L.x1-L.x0);
const tOf=x=>st.t0+(x-L.x0)/(L.x1-L.x0)*(st.t1-st.t0);
let center=0;
const yOf=v=>L.y0+(center+st.R-v)/(2*st.R)*(L.y1-L.y0);
const vOf=y=>center+st.R-(y-L.y0)/(L.y1-L.y0)*2*st.R;

function baseR(c){
  const m=c.market,last=BP.lastAt(c.ticks,c.now,'ref')||BP.lastAt(c.ticks,c.now,'cb');const p=last?(last.ref??last.cb):m.strike;
  const sig1=B.sig1||p*0.00004;let dev=0;
  const i0=U.bs(c.ticks,Math.max(m.open-60000,c.now-180000)),i1=U.bs(c.ticks,c.now+1);
  for(let i=i0;i<i1;i++){const k=c.ticks[i];if(k.ref!=null)dev=Math.max(dev,Math.abs(k.ref-m.strike));if(k.cb!=null)dev=Math.max(dev,Math.abs(k.cb-m.strike))}
  return Math.max(p*0.0005,sig1*Math.sqrt(900)*1.6,dev*1.2);
}
function windowFor(c){
  const m=c.market;
  if(st.custom)return;
  if(st.view==='contract'){st.t0=m.open-90000;st.t1=m.close+30000}
  else{st.t1=c.now+60000;st.t0=st.t1-2*3600000}
}
function niceStep(range,n){const raw=range/n,p=Math.pow(10,Math.floor(Math.log10(raw))),f=raw/p;return(f<1.5?1:f<3?2:f<7?5:10)*p}

/* per-pixel min/max decimation of one series so every observation's extreme survives */
function series(c,key){
  const i0=Math.max(0,U.bs(c.ticks,st.t0)-1),i1=Math.min(c.ticks.length,U.bs(c.ticks,Math.min(st.t1,c.now)+1));
  const out=[];let col=null,prevT=null;
  for(let i=i0;i<i1;i++){const k=c.ticks[i];if(k.t>c.now)break;const v=k[key];
    if(v==null||(prevT!=null&&k.t-prevT>3500)){if(col){out.push(col);col=null}out.push(null);prevT=k.t;if(v==null)continue}
    prevT=k.t;const x=Math.round(xOf(k.t));
    if(col&&col.x===x){col.min=Math.min(col.min,v);col.max=Math.max(col.max,v);col.last=v;col.lt=k.t}
    else{if(col)out.push(col);col={x,first:v,min:v,max:v,last:v,lt:k.t}}}
  if(col)out.push(col);return out;
}
function strokeSeries(sr){ctx.beginPath();let on=false;
  for(const c of sr){if(!c){on=false;continue}
    const pts=[c.first,c.min,c.max,c.last];
    for(const v of pts){const y=yOf(v);if(!on){ctx.moveTo(c.x,y);on=true}else ctx.lineTo(c.x,y)}}
  ctx.stroke()}
function candles(c){
  const iv=st.iv*1000,i0=Math.max(0,U.bs(c.ticks,Math.floor(st.t0/iv)*iv)),i1=U.bs(c.ticks,Math.min(st.t1,c.now)+1);
  const out=[];let cur=null;
  for(let i=i0;i<i1;i++){const k=c.ticks[i];if(k.ref==null)continue;const b=Math.floor(k.t/iv)*iv;
    if(!cur||cur.b!==b){if(cur)out.push(cur);cur={b,o:k.ref,h:k.ref,l:k.ref,c:k.ref}}else{cur.h=Math.max(cur.h,k.ref);cur.l=Math.min(cur.l,k.ref);cur.c=k.ref}}
  if(cur)out.push(cur);return out;
}

function draw(){
  const c=BP.ctx(),m=c.market;if(!m)return;
  const key=m.ticker+(c.mode==='replay'?'r':'');
  windowFor(c);
  center=m.strike;
  if(key!==st.key){st.key=key;if(!st.manual){st.Rt=st.R=baseR(c)}}
  // expand-only autoscale (axis eases; data never does)
  if(st.scale==='auto'&&!st.manual){
    let dev=0;for(const k of['ref','cb']){const i0=U.bs(c.ticks,st.t0),i1=U.bs(c.ticks,Math.min(st.t1,c.now)+1);for(let i=i0;i<i1;i++){const v=c.ticks[i][k];if(v!=null)dev=Math.max(dev,Math.abs(v-center))}}
    if(dev*1.1>st.Rt*.95)st.Rt=dev*1.25;
  }
  st.R+=(st.Rt-st.R)*.25;if(Math.abs(st.Rt-st.R)<.01)st.R=st.Rt;else st.dirty=true;
  if(!(st.R>0))st.R=st.Rt=baseR(c)||100;

  ctx.setTransform(DPR,0,0,DPR,0,0);ctx.clearRect(0,0,W,H);
  const g=ctx.createLinearGradient(0,0,0,H);g.addColorStop(0,'#071019');g.addColorStop(1,'#050a10');ctx.fillStyle=g;ctx.fillRect(0,0,W,H);
  const ys=yOf(center),xn=xOf(c.now);
  ctx.save();ctx.beginPath();ctx.rect(L.x0,L.y0,L.x1-L.x0,L.y1-L.y0);ctx.clip();
  // territories
  ctx.fillStyle='rgba(54,214,181,.035)';ctx.fillRect(L.x0,L.y0,L.x1-L.x0,ys-L.y0);
  ctx.fillStyle='rgba(168,50,70,.05)';ctx.fillRect(L.x0,ys,L.x1-L.x0,L.y1-ys);
  // grid
  const step=niceStep(2*st.R,Math.max(2,Math.min(7,(L.y1-L.y0)/34)));ctx.strokeStyle=C.grid;ctx.lineWidth=1;
  for(let v=Math.ceil((center-st.R)/step)*step;v<=center+st.R;v+=step){const y=Math.round(yOf(v))+.5;ctx.beginPath();ctx.moveTo(L.x0,y);ctx.lineTo(L.x1,y);ctx.stroke()}
  const span=st.t1-st.t0,maxL=Math.max(3,(L.x1-L.x0)/85),tstep=[15e3,30e3,60e3,120e3,300e3,600e3,900e3,1800e3,3600e3].find(s=>span/s<=maxL)||7200e3;
  for(let t=Math.ceil(st.t0/tstep)*tstep;t<=st.t1;t+=tstep){const x=Math.round(xOf(t))+.5;ctx.beginPath();ctx.moveTo(x,L.y0);ctx.lineTo(x,L.y1);ctx.stroke()}
  // contract boundaries
  const mk=c.mode==='replay'?[m]:c.markets;
  ctx.font='600 10px Inter,system-ui,sans-serif';
  mk.forEach(x=>{if(x.close<st.t0||x.open>st.t1)return;
    const xo=xOf(x.open),xc=xOf(x.close);ctx.setLineDash([3,4]);ctx.strokeStyle='rgba(197,164,109,.28)';ctx.beginPath();ctx.moveTo(xo,L.y0);ctx.lineTo(xo,L.y1);ctx.stroke();
    if(x===m){ctx.strokeStyle='rgba(197,164,109,.7)';ctx.beginPath();ctx.moveTo(xc,L.y0);ctx.lineTo(xc,L.y1);ctx.stroke()}ctx.setLineDash([]);
    if(st.view==='history'&&x!==m){ctx.strokeStyle='rgba(197,164,109,.35)';ctx.lineWidth=1;const y=yOf(x.strike);ctx.beginPath();ctx.moveTo(Math.max(L.x0,xo),y);ctx.lineTo(Math.min(L.x1,xc),y);ctx.stroke()}
    if(x.result&&xc>L.x0&&xc<L.x1&&!(c.mode==='replay'&&!BP.replay.ended)){ctx.fillStyle=x.result==='YES'?'rgba(54,214,181,.9)':'rgba(168,50,70,.95)';ctx.fillRect(xc-14,L.y0+2,28,14);ctx.fillStyle='#050a10';ctx.textAlign='center';ctx.textBaseline='middle';ctx.fillText(x.result,xc,L.y0+9.5)}});
  // future water
  if(xn<L.x1){ctx.fillStyle='rgba(186,201,214,.025)';ctx.fillRect(xn,L.y0,L.x1-xn,L.y1-L.y0)}
  // the battle line
  ctx.strokeStyle=C.gold;ctx.lineWidth=1.6;ctx.beginPath();ctx.moveTo(L.x0,Math.round(ys)+.5);ctx.lineTo(L.x1,Math.round(ys)+.5);ctx.stroke();
  ctx.font='600 10.5px Cinzel,Georgia,serif';ctx.textAlign='left';ctx.textBaseline='bottom';
  const lbl=(W<600?'BATTLE LINE  ':'THE BATTLE LINE — PRICE TO BEAT  ')+U.usd(m.strike);const lw=ctx.measureText(lbl).width;
  const lp=BP.lastAt(c.ticks,c.now,'ref'),below=lp&&lp.ref>center,lx=L.x1-lw-20,ly=below?ys+3:ys-19;
  ctx.fillStyle='rgba(5,10,16,.85)';ctx.fillRect(lx,ly,lw+12,16);ctx.fillStyle=C.gold;ctx.fillText(lbl,lx+6,ly+14);
  if(st.type==='line'){
    // fill between reference and the line, then the lines themselves
    if(st.showRef){const sr=series(c,'ref');
      const segs=[];let cur=[];for(const p of sr){if(!p){if(cur.length)segs.push(cur);cur=[];continue}cur.push(p)}if(cur.length)segs.push(cur);
      segs.forEach(sg=>{if(sg.length<2)return;const path=()=>{ctx.beginPath();ctx.moveTo(sg[0].x,ys);sg.forEach(p=>ctx.lineTo(p.x,yOf(p.last)));ctx.lineTo(sg[sg.length-1].x,ys);ctx.closePath()};
        ctx.save();ctx.beginPath();ctx.rect(L.x0,L.y0,L.x1-L.x0,ys-L.y0);ctx.clip();path();ctx.fillStyle='rgba(54,214,181,.12)';ctx.fill();ctx.restore();
        ctx.save();ctx.beginPath();ctx.rect(L.x0,ys,L.x1-L.x0,L.y1-ys);ctx.clip();path();ctx.fillStyle='rgba(168,50,70,.15)';ctx.fill();ctx.restore()});}
    if(st.showCb){ctx.strokeStyle=C.ghost;ctx.lineWidth=1.1;ctx.globalAlpha=.75;strokeSeries(series(c,'cb'));ctx.globalAlpha=1}
    if(st.showRef){ctx.lineJoin='round';ctx.strokeStyle='rgba(0,0,0,.6)';ctx.lineWidth=4;const sr=series(c,'ref');strokeSeries(sr);ctx.strokeStyle=C.text;ctx.lineWidth=1.8;strokeSeries(sr)}
  }else{
    const cs=candles(c),bw=Math.max(1,(xOf(st.iv*1000)-xOf(0))*.7);
    cs.forEach(k=>{const x=xOf(k.b+st.iv*500),up=k.c>=k.o;ctx.strokeStyle=ctx.fillStyle=up?C.teal:'#d0566b';
      ctx.beginPath();ctx.moveTo(x,yOf(k.h));ctx.lineTo(x,yOf(k.l));ctx.stroke();const y1=yOf(Math.max(k.o,k.c)),y2=yOf(Math.min(k.o,k.c));ctx.fillRect(x-bw/2,y1,bw,Math.max(1,y2-y1))});
    if(st.showCb){ctx.strokeStyle=C.ghost;ctx.lineWidth=1.1;ctx.globalAlpha=.6;strokeSeries(series(c,'cb'));ctx.globalAlpha=1}
  }
  // now line
  if(xn>L.x0&&xn<L.x1){ctx.strokeStyle='rgba(241,243,244,.25)';ctx.setLineDash([2,3]);ctx.beginPath();ctx.moveTo(xn,L.y0);ctx.lineTo(xn,L.y1);ctx.stroke();ctx.setLineDash([])}
  // endpoint
  const lr=BP.lastAt(c.ticks,c.now,'ref'),lc=BP.lastAt(c.ticks,c.now,'cb');
  if(lr&&st.showRef){const x=xOf(lr.t),y=yOf(lr.ref);if(y>=L.y0&&y<=L.y1){ctx.fillStyle='rgba(241,243,244,.18)';ctx.beginPath();ctx.arc(x,y,7,0,7);ctx.fill();ctx.fillStyle=C.text;ctx.beginPath();ctx.arc(x,y,3.4,0,7);ctx.fill();ctx.strokeStyle='#050a10';ctx.lineWidth=1.2;ctx.stroke()}}
  // crosshair
  const cr=st.cross;
  if(cr&&cr.x>=L.x0&&cr.x<=L.x1){ctx.strokeStyle='rgba(197,164,109,.55)';ctx.lineWidth=1;ctx.setLineDash([4,3]);ctx.beginPath();ctx.moveTo(cr.x+.5,L.y0);ctx.lineTo(cr.x+.5,L.y1);ctx.moveTo(L.x0,cr.y+.5);ctx.lineTo(L.x1,cr.y+.5);ctx.stroke();ctx.setLineDash([])}
  ctx.restore();
  // off-scale warnings (locked / manual zoom)
  [['ref',lr,C.text],['cb',lc,C.ghost]].forEach(([k,t,col])=>{if(!t)return;const y=yOf(t[k]);if(y<L.y0||y>L.y1){const up=y<L.y0;ctx.fillStyle=col;ctx.font='700 11px Inter,system-ui,sans-serif';ctx.textAlign='right';ctx.textBaseline=up?'top':'bottom';ctx.fillText((up?'▲ ':'▼ ')+(k==='ref'?'Reference ':'Ghost Trail ')+U.usd(t[k])+' off scale',L.x1-6,up?L.y0+4:L.y1-4)}});
  // axis
  ctx.fillStyle='#060c13';ctx.fillRect(L.x1,0,AX,H);ctx.strokeStyle='rgba(197,164,109,.25)';ctx.beginPath();ctx.moveTo(L.x1+.5,L.y0);ctx.lineTo(L.x1+.5,L.y1);ctx.stroke();
  ctx.font='500 10.5px Inter,system-ui,sans-serif';ctx.fillStyle=C.dim;ctx.textAlign='left';ctx.textBaseline='middle';
  const dec=step<1?2:0;
  const tags=[];
  tags.push({y:ys,txt:U.usd(m.strike),bg:C.gold,fg:'#120d05'});
  if(lr&&st.showRef)tags.push({y:yOf(lr.ref),txt:U.usd(lr.ref),bg:C.text,fg:'#050a10'});
  if(lc&&st.showCb)tags.push({y:yOf(lc.cb),txt:U.usd(lc.cb),bg:'rgba(120,190,240,.95)',fg:'#04121c',sm:1});
  if(cr&&cr.x<=L.x1)tags.push({y:cr.y,txt:U.usd(vOf(cr.y)),bg:'#2a3440',fg:C.text});
  tags.forEach(t=>t.y=U.clamp(t.y,L.y0+8,L.y1-8));
  const sorted=[...tags].sort((a,b)=>a.y-b.y);for(let i=1;i<sorted.length;i++)if(sorted[i].y-sorted[i-1].y<17)sorted[i].y=sorted[i-1].y+17;
  ctx.font='500 10.5px Inter,system-ui,sans-serif';ctx.fillStyle=C.dim;
  for(let v=Math.ceil((center-st.R)/step)*step;v<=center+st.R;v+=step){const y=yOf(v);if(y<L.y0+6||y>L.y1-6||tags.some(t=>Math.abs(t.y-y)<14))continue;ctx.fillText(U.usd(v,dec),L.x1+8,y)}
  ctx.font='700 11px Inter,system-ui,sans-serif';
  tags.forEach(t=>{ctx.fillStyle=t.bg;ctx.beginPath();ctx.moveTo(L.x1,t.y);ctx.lineTo(L.x1+6,t.y-8);ctx.lineTo(W-2,t.y-8);ctx.lineTo(W-2,t.y+8);ctx.lineTo(L.x1+6,t.y+8);ctx.closePath();ctx.fill();ctx.fillStyle=t.fg;ctx.fillText(t.txt,L.x1+9,t.y+.5)});
  // time axis
  ctx.fillStyle=C.dim;ctx.font='500 10.5px Inter,system-ui,sans-serif';ctx.textAlign='center';ctx.textBaseline='middle';
  for(let t=Math.ceil(st.t0/tstep)*tstep;t<=st.t1;t+=tstep){const x=xOf(t);if(x<L.x0+24||x>L.x1-24||Math.abs(x-xn)<46)continue;ctx.fillText(tstep<60e3?U.hms(t):U.hm(t),x,H-12)}
  if(xn>L.x0&&xn<L.x1){ctx.fillStyle=C.gold;ctx.font='700 10.5px Inter,system-ui,sans-serif';ctx.fillText(c.mode==='replay'?'REPLAY':'NOW',xn,H-12)}
  if(cr&&cr.x<=L.x1){const t=tOf(cr.x);ctx.fillStyle='#2a3440';const tx=U.hms(t),tw=ctx.measureText(tx).width+10;ctx.fillRect(cr.x-tw/2,H-21,tw,18);ctx.fillStyle=C.text;ctx.fillText(tx,cr.x,H-12)}
  drawFlow(c);
  // crosshair readout
  if(cr&&cr.x<=L.x1){
    const t=tOf(cr.x),i=Math.min(c.ticks.length-1,Math.max(0,U.bs(c.ticks,t))),k=c.ticks[i];
    if(k&&k.t<=c.now){const diff=k.ref!=null&&k.cb!=null?k.cb-k.ref:null;
      tip.hidden=false;
      tip.innerHTML='<b>'+U.hms(k.t)+'</b><span>Reference</span><i>'+U.usd(k.ref)+'</i><span>Ghost Trail</span><i>'+U.usd(k.cb)+'</i><span>Trail − Ref</span><i>'+(diff==null?'—':U.sgn(diff))+'</i><span>vs Battle Line</span><i>'+(k.ref==null?'—':U.sgn(k.ref-m.strike))+'</i>';
      const bx=cr.x+16+180>L.x1?cr.x-196:cr.x+16;tip.style.transform='translate('+bx+'px,'+U.clamp(cr.y-40,4,H-120)+'px)';
    }else tip.hidden=true;
  }else tip.hidden=true;
}

/* own loop: immediate redraw on new data, otherwise a slow refresh for the clock */
let lastDraw=0;
function loop(now){if(st.dirty||now-lastDraw>500){st.dirty=false;lastDraw=now;try{draw()}catch(e){console.error(e)}}requestAnimationFrame(loop)}
BP.data.on(e=>{if(e==='tick'||e==='open'||e==='settle')st.dirty=true});
BP.bus.on(e=>{if(e==='replay'){st.custom=false;st.key=null;st.manual=false;st.dirty=true}});

/* interaction */
const pos=e=>{const r=cv.getBoundingClientRect();return{x:e.clientX-r.left,y:e.clientY-r.top}};
cv.addEventListener('pointermove',e=>{const p=pos(e);
  if(st.drag){const d=st.drag;
    if(d.axis){const f=Math.exp((p.y-d.y)*.01);st.R=st.Rt=Math.max(1,d.R*f);st.manual=true}
    else{const dt=(p.x-d.x)/(L.x1-L.x0)*(d.t1-d.t0);st.t0=d.t0-dt;st.t1=d.t1-dt;st.custom=true;BP.bus.emit('chartview')}
  }
  st.cross=p.x<L.x1&&p.y>L.y0&&p.y<(L.fh?L.fy1:L.y1)?{x:p.x,y:Math.min(p.y,L.y1)}:null;st.dirty=true});
cv.addEventListener('pointerleave',()=>{st.cross=null;st.dirty=true});
cv.addEventListener('pointerdown',e=>{const p=pos(e);cv.setPointerCapture(e.pointerId);st.drag={x:p.x,y:p.y,t0:st.t0,t1:st.t1,R:st.R,axis:p.x>=L.x1}});
cv.addEventListener('pointerup',()=>{st.drag=null});
cv.addEventListener('wheel',e=>{e.preventDefault();const p=pos(e),f=Math.exp(e.deltaY*.0015);
  if(p.x>=L.x1){st.R=st.Rt=Math.max(1,st.R*f);st.manual=true}
  else{const t=tOf(p.x);st.t0=t-(t-st.t0)*f;st.t1=t+(st.t1-t)*f;st.custom=true;BP.bus.emit('chartview')}
  st.dirty=true},{passive:false});
cv.addEventListener('dblclick',()=>BP.chart.reset());

Object.assign(st,{
  reset(){st.custom=false;st.manual=false;st.scale='auto';st.key=null;st.dirty=true;BP.bus.emit('chartview')},
  zoomY(f){st.R=st.Rt=Math.max(1,st.R*f);st.manual=true;st.dirty=true},
  setLocked(v){st.scale=v?'locked':'auto';if(!v)st.manual=false;st.dirty=true},
  setView(v){st.view=v;st.custom=false;st.dirty=true},
  live(){st.custom=false;st.dirty=true},
  relayout(){layout()}
});
new ResizeObserver(layout).observe(cv);layout();requestAnimationFrame(loop);
})();
