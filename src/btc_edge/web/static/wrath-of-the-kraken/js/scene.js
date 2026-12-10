/* scene.js — CINEMATIC BATTLE RENDERER (canvas 2D, layered, own animation loop).
   Reads BP.battle only. Never reads or alters prices directly, never moves the ship with price. */
(function(){
'use strict';
const BP=window.BP,U=BP.u,B=BP.battle,bus=BP.bus;
const cv=document.getElementById('scene-cv'),ctx=cv.getContext('2d');
const RM=matchMedia('(prefers-reduced-motion: reduce)').matches;
const {clamp,lerp,ease}=U;
let W=0,H=0,DPR=1,S=1,CX=840,CY=360,time=0,last=performance.now(),visible=true,shake=0;
const HZ=330,WL0=440,SHIPX=520,SC=.84;
const Q={name:'auto',lvl:RM?0:2,rain:[60,140,220],parts:[180,380,600],fog:[1,2,3],dpr:[1,1.5,2]};
const fps={n:0,t:0,val:60,low:0,high:0};

/* ------------ visual state (eased; visuals only) ------------ */
const TGT={
  CALM:{k:.3,lan:.75,moon:.5,rough:.6,eye:.5,storm:.25,gold:0,flag:.3},
  EVEN:{k:.5,lan:.8,moon:.45,rough:.9,eye:.65,storm:.35,gold:0,flag:.4},
  PEARL:{k:.34,lan:1.05,moon:.65,rough:.8,eye:.5,storm:.25,gold:.15,flag:.7},
  PEARL2:{k:.1,lan:1.15,moon:1,rough:.7,eye:.35,storm:.1,gold:.35,flag:1},
  KRAKEN:{k:.78,lan:.62,moon:.28,rough:1.3,eye:.95,storm:.55,gold:0,flag:.35},
  KRAKEN2:{k:1,lan:.48,moon:.12,rough:1.65,eye:1.15,storm:.75,gold:0,flag:.25},
  RECKON:{k:.55,lan:.75,moon:.4,rough:1,eye:.8,storm:.5,gold:0,flag:.4},
  WIN:{k:0,lan:1.35,moon:1.1,rough:.6,eye:.2,storm:.05,gold:1,flag:1.2},
  LOSS:{k:1,lan:.2,moon:.15,rough:1.4,eye:1.2,storm:.7,gold:0,flag:.15},
  SILENT:{k:.22,lan:.5,moon:.3,rough:.45,eye:.4,storm:.4,gold:0,flag:.2}
};
const V={k:.3,lan:.75,moon:.5,rough:.6,eye:.5,storm:.25,gold:0,flag:.3,damage:0,dmgT:0,tension:0,fog:.4};
let lossSink=0;

/* ------------ helpers ------------ */
const WL=x=>WL0+V.rough*(Math.sin(x*.011+time*1.05)*5+Math.sin(x*.027-time*1.6)*2.6+Math.sin(x*.005+time*.4)*3);
const ship={x:SHIPX,y:WL0,rot:0};
function s2w(lx,ly){const c=Math.cos(ship.rot),s=Math.sin(ship.rot);return{x:ship.x+(lx*c-ly*s)*SC,y:ship.y+(lx*s+ly*c)*SC}}
function w2s(wx,wy){const dx=(wx-ship.x)/SC,dy=(wy-ship.y)/SC,c=Math.cos(-ship.rot),s=Math.sin(-ship.rot);return{x:dx*c-dy*s,y:dx*s+dy*c}}
function deckY(x){
  if(x<-165)return -140;if(x<-150)return lerp(-140,-92,(x+165)/15);
  if(x<=200){const u=(x-25)/175;return -84-8*u*u}
  if(x<=212)return lerp(-92,-104,(x-200)/12);return lerp(-104,-114,Math.min(1,(x-212)/88));
}
function line(a,b,c,d){ctx.beginPath();ctx.moveTo(a,b);ctx.lineTo(c,d);ctx.stroke()}
function rnd(a,b){return a+Math.random()*(b-a)}
let seed=11;const srnd=()=>(seed=(seed*16807)%2147483647)/2147483647;

/* ------------ particles (pooled) ------------ */
const pool=[];for(let i=0;i<600;i++)pool.push({on:false});
function spawn(o){const cap=Q.parts[Q.lvl];let n=0;for(const p of pool)if(p.on)n++;if(n>=cap)return null;
  for(const p of pool)if(!p.on){Object.assign(p,{on:true,x:0,y:0,vx:0,vy:0,g:0,life:1,max:1,r:2,a:0,va:0,drag:0,kind:'spark',grow:0},o);p.max=p.life;return p}return null}
const shots=[];let bolt=null,flash=0;

/* ------------ pre-rendered textures ------------ */
let cloudTex=null,krakenTex=null,fogTex=null;
function mk(w,h){const c=document.createElement('canvas');c.width=w;c.height=h;return c}
function buildClouds(){
  const c=mk(1300,200),g=c.getContext('2d');
  for(let pass=0;pass<2;pass++)for(let i=0;i<240;i++){
    const x=srnd()*1300,y=Math.pow(srnd(),1.6)*170+10,r=20+srnd()*70;
    for(const ox of[-1300,0,1300]){
      const gr=g.createRadialGradient(x+ox,y,0,x+ox,y,r);
      const lit=pass?'rgba(92,102,98,':'rgba(34,40,38,';
      gr.addColorStop(0,lit+(pass?.10:.55)+')');gr.addColorStop(1,lit+'0)');
      g.fillStyle=gr;g.beginPath();g.arc(x+ox,y,r,0,7);g.fill();
    }
  }
  cloudTex=c;
}
function buildFog(){
  const c=mk(1024,140),g=c.getContext('2d');
  for(let i=0;i<90;i++){const x=srnd()*1024,y=40+srnd()*60,r=30+srnd()*60;
    for(const ox of[-1024,0,1024]){const gr=g.createRadialGradient(x+ox,y,0,x+ox,y,r);gr.addColorStop(0,'rgba(170,205,200,.10)');gr.addColorStop(1,'rgba(170,205,200,0)');g.fillStyle=gr;g.beginPath();g.arc(x+ox,y,r,0,7);g.fill()}}
  fogTex=c;
}
/* the Kraken's head + mantle, drawn once: head centre at (380,330) in texture space */
function krakenShape(g){
  g.beginPath();g.ellipse(380,330,250,200,0,0,Math.PI*2);
  g.moveTo(300,150);g.bezierCurveTo(620,60,980,360,1090,760);g.lineTo(560,790);g.bezierCurveTo(470,620,330,560,300,500);g.closePath();
}
function buildKraken(){
  const c=mk(1100,800),g=c.getContext('2d');
  krakenShape(g);
  const gr=g.createRadialGradient(300,250,20,420,380,560);
  gr.addColorStop(0,'#4a2c3e');gr.addColorStop(.3,'#30203F');gr.addColorStop(.65,'#190e1a');gr.addColorStop(1,'#08040a');
  g.fillStyle=gr;g.fill('nonzero');
  g.save();krakenShape(g);g.clip('nonzero');
  // mottled skin
  for(let i=0;i<900;i++){const x=srnd()*1100,y=srnd()*800,r=3+srnd()*18;
    g.fillStyle=srnd()<.5?'rgba(168,50,70,'+(0.04+srnd()*.08)+')':'rgba(0,0,0,'+(0.08+srnd()*.15)+')';
    g.beginPath();g.ellipse(x,y,r,r*(.5+srnd()*.6),srnd()*3,0,7);g.fill()}
  // folds and ridges
  g.lineCap='round';
  for(let i=0;i<70;i++){const x=150+srnd()*850,y=120+srnd()*650;g.strokeStyle='rgba(0,0,0,'+(.25+srnd()*.25)+')';g.lineWidth=2+srnd()*4;
    g.beginPath();g.moveTo(x,y);g.quadraticCurveTo(x+40+srnd()*60,y+srnd()*40-20,x+90+srnd()*80,y+srnd()*60);g.stroke();
    g.strokeStyle='rgba(210,120,130,.06)';g.lineWidth=1.5;g.beginPath();g.moveTo(x,y-3);g.quadraticCurveTo(x+40,y-8,x+90,y);g.stroke()}
  // pores
  for(let i=0;i<700;i++){const x=srnd()*1100,y=srnd()*800;g.fillStyle='rgba(0,0,0,.28)';g.beginPath();g.arc(x,y,.8+srnd()*1.4,0,7);g.fill()}
  // rim light from the moon (upper right)
  g.globalCompositeOperation='source-atop';
  const rim=g.createLinearGradient(700,0,300,500);rim.addColorStop(0,'rgba(190,80,90,.32)');rim.addColorStop(.4,'rgba(120,40,60,.1)');rim.addColorStop(1,'rgba(0,0,0,0)');
  g.fillStyle=rim;g.fillRect(0,0,1100,800);
  g.globalCompositeOperation='source-over';
  // brow ridges and eye sockets
  g.fillStyle='rgba(5,2,6,.9)';
  [[205,335,58,40,-.2],[335,282,46,32,-.25]].forEach(e=>{g.beginPath();g.ellipse(e[0],e[1],e[2],e[3],e[4],0,7);g.fill()});
  g.strokeStyle='rgba(120,40,55,.55)';g.lineWidth=7;
  g.beginPath();g.moveTo(140,300);g.quadraticCurveTo(200,262,262,298);g.stroke();
  g.beginPath();g.moveTo(290,250);g.quadraticCurveTo(338,222,380,252);g.stroke();
  // siphon and scars
  g.strokeStyle='rgba(0,0,0,.5)';g.lineWidth=9;g.beginPath();g.moveTo(520,250);g.bezierCurveTo(600,300,640,420,610,520);g.stroke();
  g.strokeStyle='rgba(190,170,160,.18)';g.lineWidth=3;g.beginPath();g.moveTo(420,170);g.lineTo(520,230);g.moveTo(460,150);g.lineTo(540,210);g.stroke();
  // barnacle clusters
  for(let i=0;i<18;i++){const x=420+srnd()*420,y=140+srnd()*220;g.fillStyle='rgba(120,112,100,.35)';g.beginPath();g.arc(x,y,2+srnd()*3,0,7);g.fill();g.fillStyle='rgba(20,10,15,.8)';g.beginPath();g.arc(x,y,1,0,7);g.fill()}
  g.restore();
  krakenTex=c;
}

/* ------------ the Kraken: body + tentacle rigs ------------ */
const head={x:1390,y:600,sc:1.05,rot:-.1};
function hp(x,y){const c=Math.cos(head.rot),s=Math.sin(head.rot);return{x:head.x+(x*c-y*s)*head.sc,y:head.y+(x*s+y*c)*head.sc}}
function P(sp){return sp[0]==='w'?{x:sp[1],y:sp[2]}:sp[0]==='s'?s2w(sp[1],sp[2]):hp(sp[1],sp[2])}
const TD=[
 {layer:'back',base:['h',-150,-60],w:30,curl:-1,ph:0,off:-.04,
  ret:[['h',-260,40],['h',-330,80],['h',-380,60]],sea:[['w',1000,420],['w',840,250],['w',720,180]],grip:[['w',960,380],['s',-40,-300],['s',-150,-335]]},
 {layer:'back',base:['h',-90,-110],w:34,curl:1,ph:1.6,off:.02,
  ret:[['h',-200,-20],['h',-260,30],['h',-300,10]],sea:[['w',1130,330],['w',1010,160],['w',900,100]],grip:[['w',1050,320],['s',120,-330],['s',30,-370]]},
 {layer:'front',base:['h',-200,10],w:38,curl:-1,ph:3.1,off:.05,
  ret:[['h',-300,70],['h',-380,110],['h',-440,90]],sea:[['w',880,560],['s',150,30],['s',120,-40]],grip:[['s',150,40],['s',70,-50],['s',-10,-118]]},
 {layer:'front',base:['h',-150,60],w:34,curl:-1,ph:4.2,off:0,
  ret:[['h',-250,120],['h',-330,150],['h',-400,140]],sea:[['w',980,520],['s',380,-20],['s',410,-140]],grip:[['s',345,30],['s',305,-80],['s',225,-132]]},
 {layer:'front',base:['h',-60,-150],w:36,curl:1,ph:5.3,off:-.02,striker:true,
  ret:[['h',-120,-60],['h',-160,0],['h',-200,-10]],sea:[['w',1240,340],['w',1130,190],['w',1040,140]],grip:[['w',1160,330],['s',300,-235],['s',110,-150]]},
 {layer:'back',base:['h',40,-160],w:40,curl:-1,ph:.8,off:.06,
  ret:[['h',60,-60],['h',100,-20],['h',140,-40]],sea:[['w',1450,320],['w',1560,190],['w',1490,95]],grip:[['w',1330,330],['w',1210,180],['w',1080,150]]},
 {layer:'back',base:['h',170,-90],w:34,curl:1,ph:2.4,off:-.06,
  ret:[['h',220,0],['h',280,20],['h',320,0]],sea:[['w',1660,400],['w',1790,290],['w',1740,190]],grip:[['w',1600,380],['w',1640,230],['w',1520,180]]},
 {layer:'front',base:['h',-120,120],w:32,curl:1,ph:3.7,off:.03,
  ret:[['h',-220,180],['h',-300,200],['h',-360,180]],sea:[['w',980,680],['w',820,640],['w',720,600]],grip:[['w',900,650],['s',-20,80],['s',-170,40]]}
];
const N=48;
const TS=TD.map(()=>({cur:null,rec:0,strike:null,kt:.3,tip:{x:0,y:0}}));
function cr(p0,p1,p2,p3,t){const t2=t*t,t3=t2*t;return{x:.5*((2*p1.x)+(-p0.x+p2.x)*t+(2*p0.x-5*p1.x+4*p2.x-p3.x)*t2+(-p0.x+3*p1.x-3*p2.x+p3.x)*t3),y:.5*((2*p1.y)+(-p0.y+p2.y)*t+(2*p0.y-5*p1.y+4*p2.y-p3.y)*t2+(-p0.y+3*p1.y-3*p2.y+p3.y)*t3)}}
function desired(i,dt){
  const d=TD[i],st=TS[i];
  let kt=clamp(V.k+d.off*(V.k>.05&&V.k<.95?1:0),0,1);
  if(lossSink>0)kt=clamp(kt-lossSink,0,1);
  st.kt=kt;
  const ka=kt<.5?d.ret:d.sea,kb=kt<.5?d.sea:d.grip,f=ease(kt<.5?kt/.5:(kt-.5)/.5);
  const pts=[0,1,2].map(j=>{const a=P(ka[j]),b=P(kb[j]);return{x:lerp(a.x,b.x,f),y:lerp(a.y,b.y,f)}});
  const swayA=6+26*Math.max(0,1-Math.abs(kt-.5)*1.6)+V.storm*6;
  for(let j=1;j<3;j++){pts[j].x+=Math.sin(time*.55+d.ph+j)*swayA*j*.6;pts[j].y+=Math.cos(time*.75+d.ph*1.3+j)*swayA*.5*j}
  if(st.rec>0){const r=ease(Math.min(1,st.rec));for(let j=1;j<3;j++){pts[j].x+=r*130*j*.55;pts[j].y-=r*30*j}}
  if(st.strike){
    const s=st.strike,e=s.e,tg=P(s.target),hi={x:tg.x+70,y:tg.y-250};
    let tp;
    if(e<.62){tp={x:lerp(pts[2].x,hi.x,ease(e/.62)),y:lerp(pts[2].y,hi.y,ease(e/.62))}}
    else if(e<.78){const q=(e-.62)/.16;tp={x:lerp(hi.x,tg.x,q*q),y:lerp(hi.y,tg.y,q*q)}}
    else if(e<1.15){tp={x:tg.x+Math.sin(time*25)*1.5,y:tg.y}}
    else{const q=ease(Math.min(1,(e-1.15)/.6));tp={x:lerp(tg.x,pts[2].x,q),y:lerp(tg.y,pts[2].y,q)}}
    pts[1]={x:lerp(pts[0].x,tp.x,.55)+40,y:Math.min(pts[0].y,tp.y)-60};pts[2]=tp;
  }
  const b=P(d.base),all=[b,...pts],ext=[{x:2*b.x-pts[0].x,y:2*b.y-pts[0].y},...all,{x:2*pts[2].x-pts[1].x,y:2*pts[2].y-pts[1].y}];
  const out=[];
  for(let k=0;k<N;k++){const u=k/(N-1)*3,seg=Math.min(2,Math.floor(u)),t=u-seg;out.push(cr(ext[seg],ext[seg+1],ext[seg+2],ext[seg+3],t))}
  // curl the tip
  const ip=Math.floor(N*.74),cA=d.curl*(1.4+.5*Math.sin(time*.6+d.ph))*(st.strike?.3:1);
  let px=out[ip].x,py=out[ip].y,ang=0;
  for(let k=ip;k<N-1;k++){const dx=out[k+1].x-out[k].x,dy=out[k+1].y-out[k].y,fr=(k-ip)/(N-1-ip);ang=cA*Math.pow(fr,1.3);const c=Math.cos(ang),s=Math.sin(ang);const nx=px+dx*c-dy*s,ny=py+dx*s+dy*c;out[k]={x:px,y:py};px=nx;py=ny}
  out[N-1]={x:px,y:py};
  return out;
}
function updateTentacles(dt){
  TD.forEach((d,i)=>{
    const st=TS[i],des=desired(i,dt);
    if(!st.cur)st.cur=des.map(p=>({...p}));
    const fast=st.strike&&st.strike.e>.55&&st.strike.e<.82;
    for(let k=0;k<N;k++){const u=k/(N-1),rate=(fast?22:9-6*u),a=1-Math.exp(-dt*rate);st.cur[k].x+=(des[k].x-st.cur[k].x)*a;st.cur[k].y+=(des[k].y-st.cur[k].y)*a}
    st.rec=Math.max(0,st.rec-dt*.9);
    if(st.strike){const s=st.strike;const pe=s.e;s.e+=dt;if(pe<.78&&s.e>=.78)slamImpact(s);if(s.e>1.9)st.strike=null}
    st.tip=st.cur[N-1];
    // water running off raised arms
    if(Q.lvl>0)for(let k=4;k<N-4;k+=6){const p=st.cur[k];if(p.y<WL(p.x)-20&&Math.random()<dt*1.6)spawn({kind:'drop',x:p.x+rnd(-4,4),y:p.y,vy:rnd(10,40),g:520,life:1.2,r:rnd(1,2)})}
  });
}
function drawTentacle(i){
  const d=TD[i],st=TS[i];if(!st.cur)return;
  const pts=st.cur,n=pts.length,Lx=.55,Ly=-.83,ag=1+V.storm;
  const L=[],R=[],C=[];
  for(let k=0;k<n;k++){
    const a=pts[Math.max(0,k-1)],b=pts[Math.min(n-1,k+1)];let tx=b.x-a.x,ty=b.y-a.y;const tl=Math.hypot(tx,ty)||1;tx/=tl;ty/=tl;
    let nx=-ty,ny=tx;const u=k/(n-1);
    const wv=Math.sin(u*9-time*2.4+d.ph)*(4+ag*3)*u;
    const cx=pts[k].x+nx*wv,cy=pts[k].y+ny*wv;
    const w=Math.max(1.3,d.w*(.12+.88*Math.pow(1-u,1.05))*(1+Math.sin(u*14+time*1.5+d.ph)*.04));
    if(nx*Lx+ny*Ly<0){nx=-nx;ny=-ny}             // n points toward the moonlit side
    L.push([cx+nx*w,cy+ny*w]);R.push([cx-nx*w,cy-ny*w]);C.push({x:cx,y:cy,nx,ny,w,tx,ty,u});
  }
  ctx.beginPath();ctx.moveTo(L[0][0],L[0][1]);for(const p of L)ctx.lineTo(p[0],p[1]);for(let k=n-1;k>=0;k--)ctx.lineTo(R[k][0],R[k][1]);ctx.closePath();
  ctx.fillStyle='#1a0d12';ctx.fill();
  ctx.lineCap='round';ctx.lineJoin='round';
  const band=(off,col,wf)=>{for(let k=0;k<n-3;k+=3){const c0=C[k],c1=C[Math.min(n-1,k+3)];ctx.strokeStyle=col;ctx.lineWidth=Math.max(.6,(c0.w+c1.w)*.5*wf);ctx.beginPath();for(let j=k;j<=Math.min(n-1,k+3);j++){const q=C[j];const x=q.x+q.nx*q.w*off,y=q.y+q.ny*q.w*off;j===k?ctx.moveTo(x,y):ctx.lineTo(x,y)}ctx.stroke()}};
  band(-.55,'rgba(128,78,74,.55)',.5);         // pale underside flesh
  band(-.88,'rgba(0,0,0,.45)',.14);            // shadow edge
  band(.32,'rgba(58,22,32,.9)',.62);           // muscle body
  band(.58,'rgba(118,38,50,.6)',.3);           // crimson ridge
  band(.84,'rgba(214,150,130,.24)',.09);       // moonlit rim
  band(.36,'rgba(255,235,230,.09)',.05);       // wet sheen
  // skin creases
  ctx.strokeStyle='rgba(0,0,0,.4)';ctx.lineWidth=1;
  for(let k=3;k<n-2;k+=2){const q=C[k];if(q.w<3)continue;ctx.beginPath();ctx.moveTo(q.x+q.nx*q.w*.9,q.y+q.ny*q.w*.9);ctx.quadraticCurveTo(q.x+q.tx*q.w*.3,q.y+q.ty*q.w*.3,q.x-q.nx*q.w*.2,q.y-q.ny*q.w*.2);ctx.stroke()}
  // suckers on the underside, two staggered rows
  for(let k=5;k<n-1;k++){
    const q=C[k];if(q.w<3)continue;const row=k%2;if(row&&q.w<6)continue;
    const off=row?.38:.7,r=q.w*(row?.17:.22);
    const x=q.x-q.nx*q.w*off,y=q.y-q.ny*q.w*off,an=Math.atan2(q.ty,q.tx);
    ctx.fillStyle='rgba(176,140,124,.85)';ctx.beginPath();ctx.ellipse(x,y,r*1.2,r*.62,an,0,7);ctx.fill();
    ctx.fillStyle='rgba(70,32,36,.9)';ctx.beginPath();ctx.ellipse(x+q.nx*r*.12,y+q.ny*r*.12,r*.78,r*.36,an,0,7);ctx.fill();
    ctx.strokeStyle='rgba(0,0,0,.35)';ctx.lineWidth=.8;ctx.beginPath();ctx.ellipse(x,y,r*1.2,r*.62,an,0,7);ctx.stroke();
  }
}
function drawKrakenBody(){
  ctx.save();ctx.translate(head.x,head.y);ctx.rotate(head.rot);const br=1+Math.sin(time*.8)*.012;ctx.scale(head.sc*br,head.sc*br);
  ctx.drawImage(krakenTex,-380,-330);
  // tentacle roots / webbing under the head
  ctx.fillStyle='#120814';ctx.beginPath();ctx.ellipse(-60,170,230,70,0,0,7);ctx.fill();
  // gaping maw ringed with teeth, opening as the beast gains the upper hand
  const op=.35+V.k*.65+(TS.some(t=>t.strike&&t.strike.e<.8)?.3:0);
  ctx.fillStyle='#0a0306';ctx.beginPath();ctx.ellipse(-150,118,66,30*op,-.15,0,7);ctx.fill();
  const mg=ctx.createRadialGradient(-150,122,2,-150,118,60);mg.addColorStop(0,'rgba(140,20,30,'+(.55*op)+')');mg.addColorStop(1,'rgba(140,20,30,0)');ctx.fillStyle=mg;ctx.beginPath();ctx.ellipse(-150,118,62,28*op,-.15,0,7);ctx.fill();
  ctx.fillStyle='#d9ccb4';
  for(let k=0;k<16;k++){const a=k/16*Math.PI*2,ex=-150+Math.cos(a)*64,ey=118+Math.sin(a)*29*op,ix=-150+Math.cos(a)*(46+(k%3)*4),iy=118+Math.sin(a)*21*op;
    ctx.beginPath();ctx.moveTo(ex+Math.sin(a)*4,ey-Math.cos(a)*4);ctx.lineTo(ex-Math.sin(a)*4,ey+Math.cos(a)*4);ctx.lineTo(ix,iy);ctx.closePath();ctx.fill()}
  ctx.restore();
  // water pouring off the head once it breaks the surface
  const top=head.y-190*head.sc;
  if(top<WL(head.x)&&Q.lvl>0)for(let k=0;k<3;k++)if(Math.random()<.5)spawn({kind:'drop',x:head.x+rnd(-230,200)*head.sc,y:Math.max(top+30,WL(head.x)-120),vy:rnd(20,80),g:600,life:1.2,r:rnd(1.2,2.6)});
}
function eyeWorld(){return[hp(-175,5),hp(-45,-48)]}
function drawEyes(){
  const [e1,e2]=eyeWorld(),inten=V.eye,blink=(Math.sin(time*.37)>.985)?.15:1;
  [[e1,1],[e2,.72]].forEach(([e,sz])=>{
    const rx=44*sz*head.sc,ry=24*sz*head.sc*blink;
    ctx.save();ctx.globalCompositeOperation='lighter';
    const gl=ctx.createRadialGradient(e.x,e.y,0,e.x,e.y,rx*4.2);gl.addColorStop(0,'rgba(255,120,60,'+.45*inten+')');gl.addColorStop(.35,'rgba(168,50,70,'+.22*inten+')');gl.addColorStop(1,'rgba(168,50,70,0)');
    ctx.fillStyle=gl;ctx.beginPath();ctx.arc(e.x,e.y,rx*4.2,0,7);ctx.fill();ctx.restore();
    const g=ctx.createRadialGradient(e.x-rx*.2,e.y-ry*.2,1,e.x,e.y,rx);
    g.addColorStop(0,'#fff1b0');g.addColorStop(.35,'#ffb347');g.addColorStop(.75,'#d2452f');g.addColorStop(1,'#4a0b14');
    ctx.fillStyle=g;ctx.beginPath();ctx.ellipse(e.x,e.y,rx,ry,head.rot-.2,0,7);ctx.fill();
    ctx.fillStyle='#050203';ctx.beginPath();ctx.ellipse(e.x+Math.sin(time*.4)*rx*.12,e.y,rx*.62,Math.max(.6,ry*.18),head.rot-.2,0,7);ctx.fill();
    ctx.fillStyle='rgba(255,255,255,.55)';ctx.beginPath();ctx.arc(e.x-rx*.35,e.y-ry*.35,Math.max(1,rx*.08),0,7);ctx.fill();
    ctx.strokeStyle='rgba(20,4,8,.9)';ctx.lineWidth=3*head.sc;ctx.beginPath();ctx.ellipse(e.x,e.y,rx,ry,head.rot-.2,0,7);ctx.stroke();
  });
}

/* ------------ ship ------------ */
const MASTS=[{x:-120,h:330,w:170},{x:40,h:420,w:222},{x:185,h:380,w:200}];
const SAILS=[];
MASTS.forEach((m,mi)=>{const base=deckY(m.x),fr=[.24,.52,.76,.93];
  for(let s=0;s<3;s++){const top=base-m.h*fr[s+1],bot=base-m.h*fr[s]-(s===0?-6:4),w=m.w*[1,.82,.62][s];
    const holes=Array.from({length:9},()=>[srnd()*.7-.35,.2+srnd()*.65,3+srnd()*7,Array.from({length:7},()=>.55+srnd()*.6)]);
    SAILS.push({x:m.x,top,bot,w,mi,s,jag:Array.from({length:10},()=>srnd()*10-3),holes,tat:Array.from({length:3},()=>[srnd()*.8-.4,12+srnd()*26])});}});
const LANTERNS=[[-308,-162],[54,-178],[300,-132],[-170,-150]];
const DECKGUNS=[{x:70,rec:0,fl:0},{x:150,rec:0,fl:0},{x:252,rec:0,fl:0}];
const PORTS=[];for(let x=-130;x<=200;x+=40)PORTS.push({x,fl:0});
const RAILBREAK=[{x:20,d:0},{x:120,d:0},{x:-60,d:0}];

function hullPath(){
  ctx.beginPath();ctx.moveTo(-300,-154);ctx.lineTo(-170,-142);ctx.lineTo(-165,-112);ctx.lineTo(-150,-92);
  ctx.quadraticCurveTo(40,-76,200,-92);ctx.lineTo(212,-104);ctx.lineTo(302,-116);
  ctx.quadraticCurveTo(340,-62,292,2);ctx.quadraticCurveTo(0,22,-262,2);ctx.quadraticCurveTo(-294,-40,-300,-154);ctx.closePath();
}
function sail(sv){
  const dmg=V.damage,bil=10+Math.sin(time*1.6+sv.mi+sv.s)*3+V.rough*2,l=sv.x-sv.w/2,r=sv.x+sv.w/2,a=sv.top,b=sv.bot;
  ctx.beginPath();ctx.moveTo(l,a);ctx.quadraticCurveTo(sv.x,a+4,r,a);
  ctx.quadraticCurveTo(r+bil*.6,(a+b)/2,r-2,b);
  for(let k=1;k<10;k++){const x=r-2-(sv.w-4)*k/10;ctx.lineTo(x,b+bil*.5*Math.sin(Math.PI*k/10)+sv.jag[k]*(1+dmg*1.5))}
  ctx.lineTo(l+2,b);ctx.quadraticCurveTo(l-bil*.4,(a+b)/2,l,a);ctx.closePath();
  const nh=Math.min(9,2+Math.floor(dmg*7));
  for(let h=0;h<nh;h++){const ho=sv.holes[h],hx=sv.x+ho[0]*sv.w,hy=a+ho[1]*(b-a),hr=ho[2]*(h<2?1:.6+dmg);for(let j=0;j<7;j++){const an=j/7*Math.PI*2,rr=hr*ho[3][j];j?ctx.lineTo(hx+Math.cos(an)*rr,hy+Math.sin(an)*rr*.8):ctx.moveTo(hx+rr,hy)}ctx.closePath()}
  const g=ctx.createRadialGradient(sv.x+sv.w*.15,a+(b-a)*.35,4,sv.x,(a+b)/2,sv.w*.75);
  const m=.6+V.moon*.4;
  g.addColorStop(0,`rgb(${54*m|0},${58*m|0},${64*m|0})`);g.addColorStop(.55,'#17191c');g.addColorStop(1,'#08090a');
  ctx.fillStyle=g;ctx.fill('evenodd');
  ctx.strokeStyle='rgba(186,201,214,'+(.12+V.moon*.18)+')';ctx.lineWidth=1.2;ctx.stroke();
  ctx.strokeStyle='rgba(0,0,0,.35)';ctx.lineWidth=1;for(let k=1;k<4;k++){const x=l+sv.w*k/4;line(x,a+3,x+bil*.2,b-4)}
  ctx.strokeStyle='#0b0c0d';ctx.lineWidth=3;
  sv.tat.forEach((t,k)=>{const x=sv.x+t[0]*sv.w,len=t[1]*(.6+dmg);ctx.beginPath();ctx.moveTo(x,b);ctx.quadraticCurveTo(x+Math.sin(time*3+k)*5,b+len*.5,x+Math.sin(time*2.4+k)*9,b+len);ctx.stroke()});
}
function flag(){
  const fx=40,fy=deckY(40)-420-8,sz=.75+V.flag*.45,fw=70*sz,fh=44*sz;
  ctx.strokeStyle='#1c130b';ctx.lineWidth=3;line(fx,fy+6,fx,fy-fh-6);
  ctx.beginPath();const pts=[];
  for(let k=0;k<=8;k++){const u=k/8;pts.push([fx+u*fw,fy-fh+Math.sin(time*5-u*4)*4*u*sz])}
  ctx.moveTo(fx,fy-fh);pts.forEach(p=>ctx.lineTo(p[0],p[1]));
  for(let k=8;k>=0;k--){const u=k/8;ctx.lineTo(fx+u*fw,fy+Math.sin(time*5-u*4)*4*u*sz)}
  ctx.closePath();ctx.fillStyle='#0a0a0b';ctx.fill();ctx.strokeStyle='rgba(197,164,109,.75)';ctx.lineWidth=1.2;ctx.stroke();
  const cx=fx+fw*.48,cy=fy-fh/2+Math.sin(time*5-1.9)*2*sz;
  ctx.fillStyle='#e9e2cf';ctx.beginPath();ctx.arc(cx,cy-3*sz,8*sz,0,7);ctx.fill();ctx.fillRect(cx-5*sz,cy+2*sz,10*sz,5*sz);
  ctx.fillStyle='#0a0a0b';ctx.beginPath();ctx.arc(cx-3*sz,cy-4*sz,2.2*sz,0,7);ctx.arc(cx+3*sz,cy-4*sz,2.2*sz,0,7);ctx.fill();
  ctx.strokeStyle='#c5a46d';ctx.lineWidth=2*sz;line(cx-14*sz,cy-12*sz,cx+14*sz,cy+14*sz);line(cx+14*sz,cy-12*sz,cx-14*sz,cy+14*sz);
}
function lanternGlow(){
  ctx.save();ctx.globalCompositeOperation='lighter';
  LANTERNS.forEach((l,i)=>{
    const fl=V.lan*(B.state==='KRAKEN'||B.state==='KRAKEN2'?(.7+Math.random()*.35):(.92+Math.sin(time*7+i*2)*.08));
    const sw=Math.sin(time*1.4+i)*.12,p={x:l[0]+Math.sin(sw)*10,y:l[1]+10};
    const g=ctx.createRadialGradient(p.x,p.y,0,p.x,p.y,70);g.addColorStop(0,'rgba(255,200,110,'+.55*fl+')');g.addColorStop(.3,'rgba(255,170,70,'+.18*fl+')');g.addColorStop(1,'rgba(255,160,60,0)');
    ctx.fillStyle=g;ctx.beginPath();ctx.arc(p.x,p.y,70,0,7);ctx.fill();
  });
  ctx.restore();
  LANTERNS.forEach((l,i)=>{const sw=Math.sin(time*1.4+i)*.12,p={x:l[0]+Math.sin(sw)*10,y:l[1]+10};
    ctx.strokeStyle='#2a1d10';ctx.lineWidth=1.2;line(l[0],l[1],p.x,p.y-5);
    ctx.fillStyle='#1d140c';ctx.fillRect(p.x-4,p.y-6,8,12);ctx.fillStyle='rgba(255,214,140,'+Math.min(1,.5+V.lan*.5)+')';ctx.fillRect(p.x-2.5,p.y-4,5,8)});
}
function deckGun(g){
  const y=deckY(g.x),rc=g.rec*8;
  ctx.save();ctx.translate(g.x-rc,y);
  ctx.fillStyle='#2a1c10';ctx.fillRect(-12,-9,24,8);ctx.fillStyle='#120c07';ctx.beginPath();ctx.arc(-7,-2,3.6,0,7);ctx.arc(7,-2,3.6,0,7);ctx.fill();
  ctx.rotate(-.22);const gr=ctx.createLinearGradient(0,-16,0,-8);gr.addColorStop(0,'#a8834a');gr.addColorStop(1,'#3d2c16');
  ctx.fillStyle=gr;ctx.beginPath();ctx.moveTo(-12,-15);ctx.lineTo(22,-14);ctx.lineTo(22,-9);ctx.lineTo(-12,-8);ctx.closePath();ctx.fill();
  ctx.fillStyle='#c5a46d';ctx.fillRect(20,-15.5,3,7);ctx.restore();
}
function gunMuzzle(g){const y=deckY(g.x),a=-.22;return s2w(g.x+Math.cos(a)*24,y-12+Math.sin(a)*24)}
function drawShip(){
  ctx.save();ctx.translate(ship.x,ship.y);ctx.rotate(ship.rot);ctx.scale(SC,SC);
  // wake / reflection under hull
  ctx.fillStyle='rgba(255,190,110,'+.05*V.lan+')';ctx.fillRect(-300,0,600,26);
  // rigging behind sails
  ctx.strokeStyle='rgba(176,156,118,.42)';ctx.lineWidth=1.1;
  MASTS.forEach(m=>{const top=deckY(m.x)-m.h*.93,base=deckY(m.x);
    for(const dx of[-70,-35,35,70])line(m.x,top,m.x+dx,base-14);
    ctx.strokeStyle='rgba(176,156,118,.22)';for(let y=base-30;y>top+20;y-=18){const f=(base-14-y)/(base-14-top);line(m.x-70*(1-f),y,m.x+70*(1-f),y)}ctx.strokeStyle='rgba(176,156,118,.42)'});
  line(40,deckY(40)-420*.93,430,-176);line(185,deckY(185)-380*.93,430,-176);line(-120,deckY(-120)-330*.93,40,deckY(40)-420*.6);line(-120,deckY(-120)-330*.93,-300,-158);line(40,deckY(40)-420*.93,-120,deckY(-120)-330*.7);
  // bowsprit + jibs
  ctx.strokeStyle='#22170d';ctx.lineWidth=7;line(296,-112,440,-180);
  ctx.fillStyle='#121315';ctx.strokeStyle='rgba(186,201,214,.2)';ctx.lineWidth=1;
  ctx.beginPath();ctx.moveTo(432,-176);ctx.quadraticCurveTo(330,-260,190,-430);ctx.quadraticCurveTo(300,-220,320,-122);ctx.closePath();ctx.fill();ctx.stroke();
  ctx.beginPath();ctx.moveTo(380,-152);ctx.quadraticCurveTo(300,-240,190,-360);ctx.quadraticCurveTo(270,-200,262,-110);ctx.closePath();ctx.fill();ctx.stroke();
  // masts and yards
  MASTS.forEach(m=>{const base=deckY(m.x);const g=ctx.createLinearGradient(m.x-5,0,m.x+5,0);g.addColorStop(0,'#3b2a19');g.addColorStop(.5,'#5a4128');g.addColorStop(1,'#1c130b');
    ctx.strokeStyle=g;ctx.lineWidth=10;line(m.x,base,m.x,base-m.h*.6);ctx.lineWidth=6.5;line(m.x,base-m.h*.6,m.x,base-m.h);
    ctx.fillStyle='#24180e';ctx.fillRect(m.x-20,base-m.h*.62,40,6)});
  ctx.strokeStyle='#2c1f12';ctx.lineWidth=4;SAILS.forEach(sv=>line(sv.x-sv.w/2-6,sv.top,sv.x+sv.w/2+6,sv.top));
  SAILS.forEach(sail);
  flag();
  // hull
  hullPath();
  const hg=ctx.createLinearGradient(0,-150,0,10);hg.addColorStop(0,'#3a2817');hg.addColorStop(.45,'#1d130b');hg.addColorStop(1,'#060403');
  ctx.fillStyle=hg;ctx.fill();
  ctx.save();hullPath();ctx.clip();
  ctx.lineWidth=1;
  for(let k=1;k<12;k++){ctx.strokeStyle='rgba(0,0,0,.5)';ctx.beginPath();for(let x=-310;x<=320;x+=20){const y=Math.max(deckY(Math.min(300,x)),-150)+k*10.5;x===-310?ctx.moveTo(x,y):ctx.lineTo(x,y)}ctx.stroke();
    ctx.strokeStyle='rgba(150,110,70,.08)';ctx.beginPath();for(let x=-310;x<=320;x+=20){const y=Math.max(deckY(Math.min(300,x)),-150)+k*10.5+1.2;x===-310?ctx.moveTo(x,y):ctx.lineTo(x,y)}ctx.stroke()}
  for(const off of[20,52]){ctx.strokeStyle='#5d4524';ctx.lineWidth=5;ctx.beginPath();for(let x=-300;x<=320;x+=10){const y=deckY(Math.min(300,x))+off;x===-300?ctx.moveTo(x,y):ctx.lineTo(x,y)}ctx.stroke();
    ctx.strokeStyle='#c5a46d';ctx.lineWidth=1.4;ctx.beginPath();for(let x=-300;x<=320;x+=10){const y=deckY(Math.min(300,x))+off-2;x===-300?ctx.moveTo(x,y):ctx.lineTo(x,y)}ctx.stroke()}
  PORTS.forEach(p=>{const y=deckY(p.x)+36;ctx.fillStyle='#070403';ctx.fillRect(p.x-7,y-6,14,12);
    const lit=.15*V.lan+p.fl;ctx.fillStyle='rgba(255,150,60,'+Math.min(1,lit)+')';ctx.fillRect(p.x-5,y-4,10,8);
    ctx.strokeStyle='#8a6a3a';ctx.lineWidth=1.2;ctx.strokeRect(p.x-7,y-6,14,12);
    ctx.fillStyle='#2b1d10';ctx.save();ctx.translate(p.x-8,y-7);ctx.rotate(-.5);ctx.fillRect(0,-3,16,3);ctx.restore()});
  // damage: cracks
  if(V.damage>.05){ctx.strokeStyle='rgba(0,0,0,'+Math.min(.9,V.damage)+')';ctx.lineWidth=2;
    [[60,-70],[150,-80],[-40,-62]].forEach(([x,y],i)=>{if(V.damage<.2+i*.25)return;ctx.beginPath();ctx.moveTo(x,y);ctx.lineTo(x+8,y+14);ctx.lineTo(x+2,y+24);ctx.lineTo(x+12,y+40);ctx.stroke()})}
  ctx.restore();
  ctx.strokeStyle='rgba(197,164,109,.55)';ctx.lineWidth=1.4;hullPath();ctx.stroke();
  // stern: gallery windows, carving, ₿ medallion
  const lw=V.lan;
  for(let k=0;k<4;k++){const x=-292+k*19,y=-130;ctx.fillStyle='rgba(255,196,110,'+Math.min(1,.35+lw*.55)+')';ctx.beginPath();ctx.moveTo(x,y+14);ctx.lineTo(x,y+4);ctx.quadraticCurveTo(x+6,y-3,x+12,y+4);ctx.lineTo(x+12,y+14);ctx.closePath();ctx.fill();ctx.strokeStyle='#c5a46d';ctx.lineWidth=1;ctx.stroke()}
  ctx.strokeStyle='#c5a46d';ctx.lineWidth=1.6;ctx.beginPath();ctx.moveTo(-298,-142);ctx.quadraticCurveTo(-240,-150,-178,-138);ctx.stroke();
  const mg=ctx.createRadialGradient(-244,-92,1,-240,-88,13);mg.addColorStop(0,'#f3dfa8');mg.addColorStop(1,'#7a5a2a');
  ctx.fillStyle=mg;ctx.beginPath();ctx.arc(-240,-88,12,0,7);ctx.fill();ctx.strokeStyle='#3a2a14';ctx.lineWidth=1;ctx.stroke();
  ctx.fillStyle='#3a2a14';ctx.font='700 15px Georgia,serif';ctx.textAlign='center';ctx.textBaseline='middle';ctx.fillText('₿',-240,-87.5);
  // figurehead
  ctx.fillStyle='#b8955c';ctx.beginPath();ctx.moveTo(318,-96);ctx.quadraticCurveTo(334,-110,330,-84);ctx.quadraticCurveTo(326,-70,316,-74);ctx.closePath();ctx.fill();
  // deck guns and crew
  DECKGUNS.forEach(deckGun);
  CREW.forEach(c=>{if(c.role!=='climb'&&c.role!=='look')person(c)});
  // crow's nest
  const ny=deckY(40)-420*.62;
  CREW.filter(c=>c.role==='look').forEach(person);
  ctx.fillStyle='#24180e';ctx.fillRect(22,ny-14,36,14);ctx.strokeStyle='#c5a46d';ctx.lineWidth=1;ctx.strokeRect(22,ny-14,36,14);
  CREW.filter(c=>c.role==='climb').forEach(person);
  // railing (in front of legs)
  ctx.strokeStyle='#2e2013';ctx.lineWidth=2.4;
  const rail=(x0,x1)=>{ctx.beginPath();for(let x=x0;x<=x1;x+=6){const y=deckY(x)-15;x===x0?ctx.moveTo(x,y):ctx.lineTo(x,y)}ctx.stroke()};
  rail(-148,300);rail(-298,-170);
  ctx.lineWidth=1.4;for(let x=-144;x<=296;x+=9){if(RAILBREAK.some(r=>r.d>.3&&Math.abs(x-r.x)<14))continue;line(x,deckY(x)-15,x,deckY(x)-1)}
  for(let x=-294;x<=-172;x+=9)line(x,-157,x,-142);
  ctx.strokeStyle='rgba(197,164,109,.5)';ctx.lineWidth=.8;rail(-148,300);
  lanternGlow();
  // golden deck wash on victory / dominance
  if(V.gold>.02){ctx.save();ctx.globalCompositeOperation='lighter';const g=ctx.createRadialGradient(40,-140,10,40,-140,360);g.addColorStop(0,'rgba(255,205,120,'+.22*V.gold+')');g.addColorStop(1,'rgba(255,205,120,0)');ctx.fillStyle=g;ctx.fillRect(-340,-560,780,600);ctx.restore()}
  ctx.restore();
}

/* ------------ crew ------------ */
const OUT={
  cap:{coat:'#15223b',trim:'#c5a46d',shirt:'#ddd4c0',pants:'#18181d',boots:'#0a0a0b',skin:'#c4946a',hat:'captain',beard:'#2b1d14',hair:'#3a2a1c',tails:1},
  mate:{coat:'#5a1620',trim:'#c5a46d',shirt:'#e5dccb',pants:'#2b2420',boots:'#0d0b0a',skin:'#a8714b',hat:'tricorn',beard:'#1d140e',tails:1},
  g1:{vest:'#3a2a1e',shirt:'#d8cfbd',pants:'#2e3138',boots:'#121212',skin:'#d1a07a',hat:'bandana',band:'#a83246'},
  g2:{vest:'#28323a',shirt:'#cfc5b0',pants:'#2a2420',boots:'#121212',skin:'#7a4a2e',hat:'bandana',band:'#1f3b5a'},
  g3:{vest:'#45301e',shirt:'#d9d0bc',pants:'#26292e',boots:'#121212',skin:'#b98a63',hat:'none',hair:'#151010',beard:'#151010'},
  d1:{vest:'#4a3322',shirt:'#cfc6b2',pants:'#22262c',boots:'#0e0e0e',skin:'#c08a5f',hat:'tricorn'},
  d2:{coat:'#20303a',trim:'#8a7a5a',shirt:'#ddd',pants:'#1e1e22',boots:'#0e0e0e',skin:'#8a5a3c',hat:'bandana',band:'#7a1f2a',tails:1},
  d3:{vest:'#2c2c2c',shirt:'#c9c0aa',pants:'#30261c',boots:'#0e0e0e',skin:'#d6a985',hat:'none',hair:'#6a4a2a',beard:'#5a3a1a'},
  p1:{vest:'#3b3024',shirt:'#d2c8b4',pants:'#2a2a2a',boots:'#111',skin:'#9b6b48',hat:'bandana',band:'#5a4a2a'},
  r1:{vest:'#2e241a',shirt:'#c8bea8',pants:'#2b2f35',boots:'#111',skin:'#c79a72',hat:'none',hair:'#2a1a10'},
  l1:{vest:'#2a2a2a',shirt:'#d0c6b0',pants:'#222',boots:'#111',skin:'#b17d56',hat:'bandana',band:'#a83246'},
  c1:{vest:'#3a2a20',shirt:'#cfc5ae',pants:'#262626',boots:'#111',skin:'#8d5a3b',hat:'bandana',band:'#c5a46d'}
};
const CREW=[
  {role:'cap',o:OUT.cap,x:-232,home:-232,dir:1,act:'point',ph:0,t:0,w:'sword'},
  {role:'mate',o:OUT.mate,x:-110,home:-110,dir:1,act:'point',ph:1,t:0,w:'pistol'},
  {role:'gun',o:OUT.g1,x:52,home:52,dir:1,act:'load',ph:.3,t:rnd(0,2),gi:0,w:'ram'},
  {role:'gun',o:OUT.g2,x:132,home:132,dir:1,act:'load',ph:1.2,t:rnd(0,2),gi:1,w:'ram'},
  {role:'gun',o:OUT.g3,x:234,home:234,dir:1,act:'load',ph:2.2,t:rnd(0,2),gi:2,w:'ram'},
  {role:'def',o:OUT.d1,x:-20,home:-20,dir:1,act:'guard',ph:.5,t:0,w:'sword'},
  {role:'def',o:OUT.d2,x:100,home:100,dir:1,act:'guard',ph:2.5,t:0,w:'sword'},
  {role:'def',o:OUT.d3,x:190,home:190,dir:1,act:'guard',ph:4,t:0,w:'sword'},
  {role:'pull',o:OUT.p1,x:-88,home:-88,dir:-1,act:'pull',ph:0,t:0,w:null},
  {role:'fix',o:OUT.r1,x:-50,home:-50,dir:1,act:'idle',ph:3,t:0,w:'hammer'},
  {role:'look',o:OUT.l1,x:40,home:40,dir:1,act:'look',ph:0,t:0,w:'glass'},
  {role:'climb',o:OUT.c1,x:200,home:200,dir:1,act:'climb',ph:0,t:0,w:null,cl:0,cd:1}
];
function pose(c){
  const p=c.ph,a=c.act;
  const q={th1:.08,sh1:0,th2:-.08,sh2:0,lean:.02*Math.sin(p*.5),ua1:.25,fa1:.35,ua2:-.15,fa2:.3,crouch:0,jump:0,wa:.6};
  if(a==='run'){const s=Math.sin(p*9);q.th1=s*.75;q.sh1=Math.max(0,-Math.cos(p*9))*-1.1;q.th2=-s*.75;q.sh2=Math.max(0,Math.cos(p*9))*-1.1;q.lean=.28;q.ua1=-s*.8;q.ua2=s*.8;q.fa1=q.fa2=.9}
  else if(a==='slash'){const s=(p*1.6)%1;q.th1=.55;q.sh1=-.3;q.th2=-.45;q.sh2=-.1;q.lean=.22;
    q.ua1=s<.45?lerp(.6,3.0,ease(s/.45)):s<.6?lerp(3.0,1.0,(s-.45)/.15):lerp(1.0,.6,(s-.6)/.4);q.fa1=s<.45?.4:.1;q.wa=.2;q.ua2=-.6;q.fa2=.8}
  else if(a==='guard'){q.th1=.35;q.th2=-.3;q.sh1=-.2;q.lean=.12;q.ua1=1.15+Math.sin(p*2)*.08;q.fa1=.35;q.wa=-.2;q.ua2=-.4;q.fa2=.9}
  else if(a==='load'){const s=Math.sin(p*3.2);q.th1=.5;q.th2=-.5;q.sh1=-.4;q.lean=.35;q.ua1=1.45+s*.25;q.fa1=-.1+s*.2;q.ua2=1.35+s*.25;q.fa2=0;q.crouch=3}
  else if(a==='fire'){q.th1=.3;q.th2=-.4;q.lean=-.1;q.ua1=1.0;q.fa1=.5;q.ua2=2.6;q.fa2=1.6;q.crouch=2}
  else if(a==='duck'){q.crouch=9;q.th1=1.25;q.sh1=-1.7;q.th2=.9;q.sh2=-1.8;q.lean=.65;q.ua1=2.7;q.fa1=1.3;q.ua2=2.4;q.fa2=1.6}
  else if(a==='pull'){const s=Math.sin(p*3);q.lean=-.38+s*.1;q.th1=.5;q.th2=-.15;q.sh1=-.2;q.ua1=1.9+s*.3;q.fa1=.2;q.ua2=1.7+s*.3;q.fa2=.3}
  else if(a==='hammer'){const s=(Math.sin(p*7)+1)/2;q.crouch=8;q.th1=1.5;q.sh1=-1.5;q.th2=.3;q.sh2=-1.8;q.lean=.5;q.ua1=lerp(.9,2.8,s);q.fa1=.3;q.ua2=1.1;q.fa2=.5}
  else if(a==='cheer'){const s=Math.abs(Math.sin(p*4));q.jump=s*5;q.ua1=3.05;q.fa1=0;q.wa=-.1;q.ua2=2.6+Math.sin(p*4)*.2;q.fa2=.2;q.th1=.15;q.th2=-.15}
  else if(a==='point'){q.ua1=1.55;q.fa1=0;q.wa=-.05;q.ua2=-.3;q.fa2=1.6;q.th1=.2;q.th2=-.2;q.lean=.05}
  else if(a==='raise'){q.ua1=2.95;q.fa1=.05;q.wa=-.1;q.ua2=-.3;q.fa2=1.5;q.th1=.25;q.th2=-.25}
  else if(a==='look'){q.ua1=2.0;q.fa1=1.25;q.ua2=1.6;q.fa2=1.0}
  else if(a==='climb'){const s=Math.sin(p*5);q.ua1=2.8+s*.3;q.fa1=.2;q.ua2=2.8-s*.3;q.fa2=.2;q.th1=.6+s*.4;q.sh1=-1;q.th2=.6-s*.4;q.sh2=-1}
  return q;
}
function person(c){
  const o=c.o,q=pose(c);
  const fy=c.role==='look'?deckY(40)-420*.62:c.role==='climb'?c.cy:deckY(c.x);
  ctx.save();ctx.translate(c.x,fy-q.jump);ctx.scale(c.dir*1.35,1.35);
  const hip={x:0,y:-22+q.crouch};
  const leg=(th,sh,col)=>{const k={x:hip.x+Math.sin(th)*11,y:hip.y+Math.cos(th)*11},f={x:k.x+Math.sin(th+sh)*11,y:k.y+Math.cos(th+sh)*11};
    ctx.strokeStyle=o.pants;ctx.lineWidth=5.4;ctx.beginPath();ctx.moveTo(hip.x,hip.y);ctx.lineTo(k.x,k.y);ctx.lineTo(lerp(k.x,f.x,.4),lerp(k.y,f.y,.4));ctx.stroke();
    ctx.strokeStyle=o.boots;ctx.lineWidth=6;ctx.beginPath();ctx.moveTo(lerp(k.x,f.x,.35),lerp(k.y,f.y,.35));ctx.lineTo(f.x,f.y);ctx.lineTo(f.x+3.5,f.y);ctx.stroke()};
  const neck={x:hip.x+Math.sin(q.lean)*17,y:hip.y-Math.cos(q.lean)*17},sh={x:lerp(hip.x,neck.x,.88),y:lerp(hip.y,neck.y,.88)};
  const arm=(ua,fa,col)=>{const e={x:sh.x+Math.sin(ua)*9,y:sh.y+Math.cos(ua)*9},h={x:e.x+Math.sin(ua+fa)*8.5,y:e.y+Math.cos(ua+fa)*8.5};
    ctx.strokeStyle=col;ctx.lineWidth=4.4;ctx.beginPath();ctx.moveTo(sh.x,sh.y);ctx.lineTo(e.x,e.y);ctx.lineTo(h.x,h.y);ctx.stroke();
    ctx.fillStyle=o.skin;ctx.beginPath();ctx.arc(h.x,h.y,2,0,7);ctx.fill();return{h,ang:ua+fa}};
  const sleeve=o.coat||o.shirt;
  ctx.lineCap='round';ctx.lineJoin='round';
  arm(q.ua2,q.fa2,o.coat?shade(o.coat):'#9b9382');
  leg(q.th2,q.sh2);
  // torso / coat
  const px=Math.cos(q.lean),py=Math.sin(q.lean);
  ctx.fillStyle=o.coat||o.vest||o.shirt;
  ctx.beginPath();ctx.moveTo(neck.x-px*6.5,neck.y-py*6.5);ctx.lineTo(neck.x+px*6.5,neck.y+py*6.5);ctx.lineTo(hip.x+px*6,hip.y+py*6+(o.tails?7:2));ctx.lineTo(hip.x-px*6.5,hip.y-py*6+(o.tails?9:2));ctx.closePath();ctx.fill();
  if(o.vest){ctx.fillStyle=o.shirt;ctx.beginPath();ctx.moveTo(neck.x-1,neck.y);ctx.lineTo(neck.x+3,neck.y+1);ctx.lineTo(hip.x+1.5,hip.y-2);ctx.lineTo(hip.x-1.5,hip.y-2);ctx.closePath();ctx.fill()}
  if(o.trim){ctx.strokeStyle=o.trim;ctx.lineWidth=1;ctx.beginPath();ctx.moveTo(neck.x+px*1.5,neck.y+1);ctx.lineTo(hip.x+px*2,hip.y+(o.tails?7:2));ctx.stroke();ctx.beginPath();ctx.moveTo(hip.x-px*6.5,hip.y+5);ctx.lineTo(hip.x+px*6,hip.y+5);ctx.stroke()}
  ctx.fillStyle='#2a1a0e';ctx.fillRect(hip.x-6,hip.y-2.5,12,3);ctx.fillStyle='#c5a46d';ctx.fillRect(hip.x-1.2,hip.y-2.5,2.4,3);
  leg(q.th1,q.sh1);
  // head
  const hd={x:neck.x+Math.sin(q.lean)*5.5,y:neck.y-Math.cos(q.lean)*5.5};
  ctx.fillStyle=o.skin;ctx.beginPath();ctx.arc(hd.x,hd.y,5.1,0,7);ctx.fill();
  if(o.hair){ctx.fillStyle=o.hair;ctx.beginPath();ctx.arc(hd.x-.8,hd.y-1.2,5.1,Math.PI*.95,Math.PI*2.05);ctx.fill()}
  if(o.beard){ctx.fillStyle=o.beard;ctx.beginPath();ctx.arc(hd.x+.6,hd.y+1.6,3.9,.1,Math.PI-.3);ctx.fill()}
  ctx.fillStyle='#120c08';ctx.fillRect(hd.x+2,hd.y-1.6,1.4,1.4);
  if(o.hat==='captain'||o.hat==='tricorn'){const big=o.hat==='captain'?1.25:1;ctx.fillStyle='#0c0c0f';ctx.beginPath();ctx.moveTo(hd.x-9*big,hd.y-3);ctx.quadraticCurveTo(hd.x,hd.y-5,hd.x+10*big,hd.y-4);ctx.lineTo(hd.x+4*big,hd.y-11*big);ctx.quadraticCurveTo(hd.x-1,hd.y-13*big,hd.x-5*big,hd.y-10*big);ctx.closePath();ctx.fill();
    if(o.hat==='captain'){ctx.strokeStyle='#c5a46d';ctx.lineWidth=1.1;ctx.stroke();ctx.strokeStyle='#d8d2c4';ctx.lineWidth=1.6;ctx.beginPath();ctx.moveTo(hd.x-2,hd.y-10);ctx.quadraticCurveTo(hd.x-12,hd.y-20+Math.sin(time*3)*1.5,hd.x-16,hd.y-11);ctx.stroke()}}
  else if(o.hat==='bandana'){ctx.fillStyle=o.band;ctx.beginPath();ctx.arc(hd.x,hd.y-1.2,5.4,Math.PI*1.02,Math.PI*2-.02);ctx.fill();ctx.strokeStyle=o.band;ctx.lineWidth=1.8;ctx.beginPath();ctx.moveTo(hd.x-5,hd.y-1);ctx.lineTo(hd.x-9,hd.y+2+Math.sin(time*6+c.ph));ctx.stroke()}
  // weapon arm
  const A=arm(q.ua1,q.fa1,o.coat?o.coat:'#b8af9c'),h=A.h,wa=A.ang+q.wa;
  if(c.w==='sword'&&!['pull','hammer','load','fire','look','climb'].includes(c.act)){
    const dx=Math.sin(wa),dy=Math.cos(wa);ctx.strokeStyle='#c5a46d';ctx.lineWidth=2;line(h.x-dy*3,h.y+dx*3,h.x+dy*3,h.y-dx*3);
    ctx.strokeStyle='#dfe6ea';ctx.lineWidth=2.1;ctx.beginPath();ctx.moveTo(h.x,h.y);ctx.quadraticCurveTo(h.x+dx*12+dy*2.5,h.y+dy*12-dx*2.5,h.x+dx*22+dy*1,h.y+dy*22-dx*1);ctx.stroke();
    if(c.act==='slash'){ctx.strokeStyle='rgba(230,240,245,.25)';ctx.lineWidth=5;ctx.beginPath();ctx.arc(sh.x,sh.y,26,-1.9,-0.2);ctx.stroke()}}
  else if(c.w==='pistol'){ctx.strokeStyle='#3a2a1a';ctx.lineWidth=2.5;const dx=Math.sin(wa),dy=Math.cos(wa);line(h.x,h.y,h.x+dx*9,h.y+dy*9)}
  else if(c.w==='ram'&&c.act==='load'){ctx.strokeStyle='#6b4a2a';ctx.lineWidth=1.8;line(h.x-14,h.y+1,h.x+16,h.y-2)}
  else if(c.w==='ram'&&c.act==='fire'){ctx.strokeStyle='#4a321c';ctx.lineWidth=1.6;const dx=Math.sin(wa),dy=Math.cos(wa);line(h.x,h.y,h.x+dx*16,h.y+dy*16);ctx.fillStyle='rgba(255,170,60,.9)';ctx.beginPath();ctx.arc(h.x+dx*16,h.y+dy*16,1.8,0,7);ctx.fill()}
  else if(c.w==='hammer'&&c.act==='hammer'){const dx=Math.sin(wa),dy=Math.cos(wa);ctx.strokeStyle='#5a3e22';ctx.lineWidth=1.8;line(h.x,h.y,h.x+dx*9,h.y+dy*9);ctx.fillStyle='#777';ctx.fillRect(h.x+dx*9-2.5,h.y+dy*9-2.5,5,5)}
  else if(c.w==='glass'){const dx=Math.sin(wa),dy=Math.cos(wa);ctx.strokeStyle='#b08a3a';ctx.lineWidth=2.6;line(h.x,h.y,h.x+dy*-1+dx*1+10,h.y-2)}
  ctx.restore();
}
function shade(hex){const n=parseInt(hex.slice(1),16),r=(n>>16)*.7|0,g=((n>>8)&255)*.7|0,b=(n&255)*.7|0;return`rgb(${r},${g},${b})`}

/* crew behaviour */
const fireRate={CALM:0,EVEN:9,PEARL:4.4,PEARL2:3.2,KRAKEN:6,KRAKEN2:5,RECKON:8,WIN:0,LOSS:0,SILENT:0};
function fireGun(gi,delay=0){setTimeout(()=>{const c=CREW.find(x=>x.gi===gi);if(c){c.act='fire';c.t=.55}},delay)}
function doFire(gi){
  const g=DECKGUNS[gi];g.rec=1;g.fl=1;const m=gunMuzzle(g);
  for(let k=0;k<10;k++)spawn({kind:'smoke',x:m.x+rnd(-4,4),y:m.y+rnd(-4,4),vx:rnd(15,60),vy:rnd(-25,-5),r:rnd(6,12),grow:22,life:rnd(1.6,2.6)});
  for(let k=0;k<8;k++)spawn({kind:'spark',x:m.x,y:m.y,vx:rnd(80,260),vy:rnd(-80,40),r:rnd(1,2.4),life:.35});
  flash=Math.max(flash,.35);
  // target the most threatening raised arm
  let best=-1,bs=-1;TS.forEach((t,i)=>{const tp=t.tip;if(!tp||tp.y>WL(tp.x)-10)return;const sc=t.kt+(TD[i].striker?.2:0)+(t.strike?.6:0)-(t.rec*.5);if(sc>bs){bs=sc;best=i}});
  const tgt=best>=0?TS[best].tip:{x:m.x+rnd(250,450),y:WL(m.x+350)};
  shots.push({x0:m.x,y0:m.y,x1:tgt.x,y1:tgt.y,ti:best,e:0,dur:rnd(.45,.7)});
  bus.emit('sfx','cannon');
}
function broadside(){const p=PORTS[Math.floor(Math.random()*PORTS.length)];p.fl=1;const w=s2w(p.x,deckY(p.x)+36);
  for(let k=0;k<8;k++)spawn({kind:'smoke',x:w.x,y:w.y,vx:rnd(-20,30),vy:rnd(-30,-8),r:rnd(5,10),grow:18,life:rnd(1.5,2.4)});bus.emit('sfx','cannon')}
function updateCrew(dt){
  const st=B.state,threat=TS.map((t,i)=>({i,tip:t.tip,kt:t.kt})).filter(o=>TD[o.i].layer==='front'&&o.kt>.6&&o.tip&&o.tip.y<WL(o.tip.x)-20).map(o=>({...o,l:w2s(o.tip.x,o.tip.y)})).filter(o=>o.l.x>-150&&o.l.x<300);
  const striking=TS.some(t=>t.strike&&t.strike.e<.8);
  CREW.forEach(c=>{
    c.ph+=dt;c.t-=dt;
    const go=(x,sp=55)=>{const d=x-c.x;if(Math.abs(d)<3)return true;c.dir=Math.sign(d);c.x+=Math.sign(d)*Math.min(Math.abs(d),sp*dt);c.act='run';return false};
    if(c.role==='cap'){c.dir=1;c.act=(st==='WIN'||st==='PEARL2')?'raise':st==='KRAKEN2'||st==='LOSS'?(Math.sin(time*.8)>0?'raise':'point'):st==='CALM'||st==='SILENT'?'look':'point';if(c.act==='look')c.w='sword'}
    else if(c.role==='mate'){
      if(st==='WIN'){c.act='cheer';return}
      if(['EVEN','PEARL','PEARL2','KRAKEN','KRAKEN2'].includes(st)){if(c.t<=0){c.tgt=c.tgt===-110?20:-110;c.t=rnd(5,9)}if(go(c.tgt??-110,60)){c.dir=1;c.act='point'}}
      else{if(go(-110))c.act=st==='LOSS'?'duck':'idle'}
    }
    else if(c.role==='gun'){
      if(c.act==='fire'){if(c.t<=.4&&!c.fired){c.fired=true;doFire(c.gi)}if(c.t<=0){c.fired=false;c.act='load';c.t=rnd(2.2,3)}return}
      if(st==='WIN'&&c.cheer){c.act='cheer';return}
      if(st==='LOSS'||striking&&Math.abs(c.x-170)<120&&Math.random()<.02){c.act='duck';c.t=.6;return}
      if(c.act==='duck'&&c.t>0)return;
      if(c.act==='load'&&c.t>0)return;
      c.act='load';c.ph+=0;
      const r=fireRate[st]||0;
      if(r&&!B.silent){c.next=(c.next??rnd(0,r))-dt;if(c.next<=0){c.next=r*rnd(.7,1.3);c.act='fire';c.t=.55}}
    }
    else if(c.role==='def'){
      if(st==='WIN'){c.act='cheer';return}
      if(st==='LOSS'){if(go(c.home-60,70))c.act='duck';return}
      if(striking&&c.t<=0){c.act='duck';c.t=.9;return}
      if(c.act==='duck'&&c.t>0)return;
      if(st==='CALM'||st==='SILENT'){if(go(c.home,30))c.act='idle';return}
      const mine=threat.length?threat[(CREW.indexOf(c))%threat.length]:null;
      if(mine){const tx=clamp(mine.l.x-14,-140,290);if(go(tx,75)){c.dir=1;c.act='slash'}}
      else{if(go(c.home,45)){c.dir=1;c.act=st==='PEARL2'&&Math.sin(time*.7+c.ph)>.6?'cheer':'guard'}}
    }
    else if(c.role==='pull'){c.act=st==='WIN'?'cheer':st==='LOSS'?'duck':'pull';c.ph+=dt*(st==='CALM'?0:.6)}
    else if(c.role==='fix'){
      const br=RAILBREAK.find(r=>r.d>.3);
      if(st==='WIN'){c.act='cheer';return}
      if(br||V.damage>.25){const tx=br?br.x:-30;if(go(tx,60)){c.act='hammer';if(br)br.d=Math.max(0,br.d-dt*.05)}}
      else if(go(c.home,30))c.act='idle';
    }
    else if(c.role==='look'){c.act='look';c.dir=1}
    else if(c.role==='climb'){
      c.act=st==='WIN'?'cheer':'climb';
      const base=deckY(185),top=base-380*.6;
      c.cl+=dt*.07*c.cd*(st==='CALM'?.5:1);if(c.cl>1){c.cl=1;c.cd=-1}if(c.cl<0){c.cl=0;c.cd=1}
      c.cy=lerp(base,top,c.cl);c.x=185+70*(1-c.cl)*.9;
    }
  });
}

/* ------------ Kraken behaviour (visual timers + market events) ------------ */
const atkEvery={EVEN:16,KRAKEN:9,KRAKEN2:6};let atkT=6;
function strike(big){
  const opts=[4,1,0,2].filter(i=>!TS[i].strike);if(!opts.length)return;
  const i=big?4:opts[Math.floor(Math.random()*opts.length)],d=TD[i];
  const target=d.layer==='back'?['s',MASTS[i===0?0:1].x+6,deckY(MASTS[i===0?0:1].x)-MASTS[i===0?0:1].h*.55]:['s',rnd(-60,240),-96];
  TS[i].strike={e:0,target,big};
  CREW.forEach(c=>{if(c.role==='def'||c.role==='gun'){const l=target[1];if(Math.abs(c.x-l)<90){c.act='duck';c.t=1.2}}});
  bus.emit('sfx','growl');
}
function slamImpact(s){
  const p=P(s.target);V.dmgT=Math.min(1,V.dmgT+(s.big?.3:.15));
  if(!RM)shake=Math.max(shake,s.big?.9:.5);
  for(let k=0;k<16;k++)spawn({kind:'wood',x:p.x,y:p.y,vx:rnd(-160,160),vy:rnd(-220,-60),g:520,r:rnd(3,7),a:rnd(0,6),va:rnd(-10,10),life:rnd(1.6,2.6)});
  for(let k=0;k<12;k++)spawn({kind:'water',x:p.x,y:p.y,vx:rnd(-140,140),vy:rnd(-200,-40),g:480,r:rnd(1.5,3),life:1});
  const l=w2s(p.x,p.y);const rb=RAILBREAK.reduce((a,r)=>Math.abs(r.x-l.x)<Math.abs(a.x-l.x)?r:a,RAILBREAK[0]);if(Math.abs(rb.x-l.x)<80)rb.d=1;
  bus.emit('sfx','slam');
}
function hitArm(sh){
  if(sh.ti>=0){TS[sh.ti].rec=1;const p=TS[sh.ti].tip;
    for(let k=0;k<14;k++)spawn({kind:'ichor',x:p.x,y:p.y,vx:rnd(-160,160),vy:rnd(-160,40),g:420,r:rnd(1.5,3.5),life:.9});
    for(let k=0;k<6;k++)spawn({kind:'spark',x:p.x,y:p.y,vx:rnd(-120,120),vy:rnd(-120,120),r:2,life:.25});
    if(TS[sh.ti].strike&&TS[sh.ti].strike.e<.6)TS[sh.ti].strike.e=1.2;
  }else splash(sh.x1,sh.y1,1);
}
function splash(x,y,s){for(let k=0;k<18*s;k++)spawn({kind:'water',x:x+rnd(-8,8),y,vx:rnd(-50,50),vy:rnd(-260,-90)*s,g:520,r:rnd(1.4,3),life:1.1})}

bus.on((e,x)=>{
  if(e==='volley'){[0,1,2].forEach((g,k)=>fireGun(g,k*140));setTimeout(broadside,300)}
  else if(e==='attack')strike(x&&x.strength>1.6);
  else if(e==='reversal'){if(x.dir>0){[0,1,2].forEach((g,k)=>fireGun(g,k*120));CREW.forEach(c=>{if(c.role==='def'){c.act='cheer';c.t=1}})}else strike(true)}
  else if(e==='win'){[0,1,2].forEach((g,k)=>{fireGun(g,k*160);fireGun(g,900+k*160)});for(let k=0;k<4;k++)setTimeout(broadside,200+k*250);CREW.forEach(c=>c.cheer=true)}
  else if(e==='loss'){strike(true);setTimeout(()=>{lossSink=0},0);setTimeout(()=>{lossSink=.01},2600)}
  else if(e==='reset'){V.dmgT=0;lossSink=0;CREW.forEach(c=>c.cheer=false);RAILBREAK.forEach(r=>r.d=Math.min(r.d,.6))}
  else if(e==='state'&&x.to==='KRAKEN2'&&!RM){bolt=mkBolt(true)}
});

/* ------------ sky, sea, weather ------------ */
function mkBolt(crim){const x=rnd(900,1550),pts=[[x,40]];let cx=x,cy=40;while(cy<HZ){cy+=rnd(14,30);cx+=rnd(-28,28);pts.push([cx,cy])}flash=Math.max(flash,crim?.35:.25);bus.emit('sfx','thunder');return{pts,life:1,crim}}
const rain=[];
function initRain(){rain.length=0;for(let i=0;i<220;i++)rain.push({x:Math.random(),y:Math.random(),v:.8+Math.random()*.6,l:10+Math.random()*14})}
const snow=[];for(let i=0;i<70;i++)snow.push({x:rnd(100,1700),y:rnd(450,720),v:rnd(2,8),r:rnd(.6,1.6)});
function drawSkyAndSea(x0,x1){
  // moon
  const mx=1560,my=105,mb=.55+V.moon*.45;
  const halo=ctx.createRadialGradient(mx,my,10,mx,my,300);halo.addColorStop(0,'rgba(200,215,225,'+.32*mb+')');halo.addColorStop(1,'rgba(200,215,225,0)');
  ctx.fillStyle=halo;ctx.fillRect(mx-300,my-300,600,600);
  const md=ctx.createRadialGradient(mx-8,my-8,4,mx,my,34);md.addColorStop(0,'#f4f6f2');md.addColorStop(1,'#a9b4b8');
  ctx.globalAlpha=.75+V.moon*.25;ctx.fillStyle=md;ctx.beginPath();ctx.arc(mx,my,34,0,7);ctx.fill();ctx.globalAlpha=1;
  ctx.fillStyle='rgba(120,130,135,.25)';[[-10,-6,7],[9,6,5],[4,-14,4]].forEach(c=>{ctx.beginPath();ctx.arc(mx+c[0],my+c[1],c[2],0,7);ctx.fill()});
  // clouds (two layers)
  const span=2600;
  for(const [sp,y,al] of[[6,10,1],[14,40,.8]]){
    const off=-((time*sp)%span);ctx.globalAlpha=al*(1-V.moon*.35)+V.storm*.2;
    for(let x=off+x0-((x0-off)%span)-span;x<x1+span;x+=span)ctx.drawImage(cloudTex,x,y,span,400);
    ctx.globalAlpha=1;
  }
  if(bolt){ctx.save();ctx.strokeStyle=bolt.crim?`rgba(255,90,110,${bolt.life})`:`rgba(230,240,255,${bolt.life})`;ctx.shadowColor=bolt.crim?'#a83246':'#bcd';ctx.shadowBlur=18;ctx.lineWidth=2.4;ctx.beginPath();bolt.pts.forEach((p,k)=>k?ctx.lineTo(p[0],p[1]):ctx.moveTo(p[0],p[1]));ctx.stroke();ctx.restore()}
  // moonlight breaking through when the Pearl commands the seas
  if(V.moon>.7){ctx.save();ctx.globalCompositeOperation='lighter';const a=(V.moon-.7)*.5;
    const g=ctx.createRadialGradient(mx,my,20,mx-300,my+200,900);g.addColorStop(0,'rgba(210,225,235,'+a*.6+')');g.addColorStop(1,'rgba(210,225,235,0)');ctx.fillStyle=g;ctx.fillRect(x0,0,x1-x0,WL0);ctx.restore()}
  // far sea between horizon and surface
  const sg=ctx.createLinearGradient(0,HZ,0,WL0+10);sg.addColorStop(0,'#1b2624');sg.addColorStop(1,'#0b1517');
  ctx.fillStyle=sg;ctx.fillRect(x0,HZ,x1-x0,WL0-HZ+30);
  ctx.fillStyle='rgba(200,215,220,'+.10*mb+')';ctx.fillRect(x0,HZ-1,x1-x0,2);
  for(let r=1;r<=14;r++){const f=r/14,y=HZ+(WL0-HZ)*Math.pow(f,1.5);ctx.strokeStyle='rgba(150,185,185,'+(.03+.07*f)+')';ctx.lineWidth=.6+f*1.4;ctx.beginPath();
    for(let x=x0;x<=x1;x+=24){const yy=y+Math.sin(x*.02*(2-f)+time*(1+f)+r)*(1+f*3)*V.rough;x===x0?ctx.moveTo(x,yy):ctx.lineTo(x,yy)}ctx.stroke()}
  for(let k=0;k<26;k++){const y=HZ+6+k*4.2,w=rnd(6,30)*(1+k*.05);ctx.fillStyle='rgba(220,230,235,'+(.08+.25*mb*Math.random())+')';ctx.fillRect(mx-w/2+Math.sin(time*2+k)*8,y,w,1.3)}
}
function surfacePath(x0,x1,dy){ctx.beginPath();ctx.moveTo(x0,WL(x0)+dy);for(let x=x0;x<=x1+20;x+=20)ctx.lineTo(x,WL(x)+dy)}
function drawUnderwater(x0,x1){
  surfacePath(x0,x1,0);ctx.lineTo(x1+20,760);ctx.lineTo(x0,760);ctx.closePath();
  const g=ctx.createLinearGradient(0,WL0,0,740);g.addColorStop(0,'#0d2a2b');g.addColorStop(.4,'#071718');g.addColorStop(1,'#020607');ctx.fillStyle=g;ctx.fill();
  ctx.save();ctx.globalCompositeOperation='lighter';
  for(let k=0;k<5;k++){const x=300+k*260+Math.sin(time*.2+k)*40;const sg=ctx.createLinearGradient(0,WL0,0,700);sg.addColorStop(0,'rgba(120,190,180,.07)');sg.addColorStop(1,'rgba(120,190,180,0)');ctx.fillStyle=sg;ctx.beginPath();ctx.moveTo(x,WL0);ctx.lineTo(x+40,WL0);ctx.lineTo(x+140,720);ctx.lineTo(x+60,720);ctx.closePath();ctx.fill()}
  ctx.restore();
  ctx.fillStyle='rgba(160,200,190,.25)';snow.forEach(s=>{s.y-=s.v*.02;if(s.y<WL0+10)s.y=720;ctx.beginPath();ctx.arc(s.x+Math.sin(time*.3+s.y)*6,s.y,s.r,0,7);ctx.fill()});
}
function drawMurk(x0,x1){
  surfacePath(x0,x1,2);ctx.lineTo(x1+20,760);ctx.lineTo(x0,760);ctx.closePath();
  const g=ctx.createLinearGradient(0,WL0,0,740);g.addColorStop(0,'rgba(8,34,36,.26)');g.addColorStop(.5,'rgba(3,14,16,.4)');g.addColorStop(1,'rgba(1,4,6,.7)');ctx.fillStyle=g;ctx.fill();
}
function drawSurface(x0,x1){
  // foreground crest hides the hull's waterline and where arms break the surface
  surfacePath(x0,x1,-4);for(let x=x1+20;x>=x0;x-=20)ctx.lineTo(x,WL(x)+16);ctx.closePath();
  ctx.fillStyle='rgba(10,40,42,.55)';ctx.fill();
  ctx.strokeStyle='rgba(200,230,228,.55)';ctx.lineWidth=1.6;surfacePath(x0,x1,-3);ctx.stroke();
  ctx.strokeStyle='rgba(230,245,245,.18)';ctx.lineWidth=4;surfacePath(x0,x1,-1);ctx.stroke();
  // foam around the hull and arms
  ctx.fillStyle='rgba(235,245,245,.35)';
  for(let k=0;k<24;k++){const x=SHIPX-220+k*19+Math.sin(time*2+k)*4;ctx.beginPath();ctx.ellipse(x,WL(x)-2,rnd(4,10),1.6,0,0,7);ctx.fill()}
  TS.forEach(t=>{if(!t.cur)return;for(let k=1;k<N;k+=2){const a=t.cur[k-1],b=t.cur[k];const wa=WL(a.x),wb=WL(b.x);if((a.y-wa)*(b.y-wb)<0){ctx.beginPath();ctx.ellipse(b.x,wb-2,14+Math.sin(time*5+k)*3,3,0,0,7);ctx.fill();if(Math.random()<.08&&Q.lvl)spawn({kind:'water',x:b.x+rnd(-6,6),y:wb,vx:rnd(-40,40),vy:rnd(-120,-40),g:500,r:rnd(1,2.2),life:.8})}}});
}
function drawFog(x0,x1,y,al,sp){if(!fogTex)return;const off=-((time*sp)%1024)*1.6;ctx.globalAlpha=al;for(let x=x0+off-1640;x<x1+1640;x+=1638)ctx.drawImage(fogTex,x,y,1640,180);ctx.globalAlpha=1}

/* ------------ frame ------------ */
function resize(){
  const r=cv.getBoundingClientRect();W=Math.max(1,r.width);H=Math.max(1,r.height);
  DPR=Math.min(Q.dpr[Q.lvl],devicePixelRatio||1);cv.width=Math.round(W*DPR);cv.height=Math.round(H*DPR);
  S=Math.min(W/1650,H/630);CX=1010;CY=Math.max(335,655-H/S/2);
}
function update(dt){
  time+=dt;
  const tg=TGT[B.state]||TGT.CALM,r=1-Math.exp(-dt*(RM?.4:.7));
  for(const k in tg)V[k]+=(tg[k]-V[k])*r;
  V.tension+=(B.tension-V.tension)*r;
  V.storm=Math.min(1,V.storm+V.tension*.25*r);
  if(lossSink>0)lossSink=Math.min(1,lossSink+dt*.35);
  V.dmgT=B.state==='KRAKEN2'?Math.min(1,V.dmgT+dt*.01):V.dmgT;
  V.damage+=(V.dmgT-V.damage)*(1-Math.exp(-dt*(V.dmgT<V.damage?.25:2)));
  ship.y=WL0+6+Math.sin(time*.9)*2.6*V.rough;ship.rot=Math.sin(time*.6)*.016*V.rough+Math.sin(time*1.3)*.005;
  head.y=lerp(720,500,clamp(V.k,0,1))+Math.sin(time*.5)*8+(lossSink>0?lossSink*240:0);head.x=1390+Math.sin(time*.3)*10;head.rot=-.1+Math.sin(time*.4)*.03;
  updateTentacles(dt);updateCrew(dt);
  DECKGUNS.forEach(g=>{g.rec=Math.max(0,g.rec-dt*3);g.fl=Math.max(0,g.fl-dt*4)});PORTS.forEach(p=>p.fl=Math.max(0,p.fl-dt*3));
  for(const p of pool){if(!p.on)continue;p.life-=dt;if(p.life<=0){p.on=false;continue}p.vy+=p.g*dt;p.x+=p.vx*dt;p.y+=p.vy*dt;p.a+=p.va*dt;p.r+=p.grow*dt*.1;
    if(p.kind==='wood'&&p.y>WL(p.x)){p.vy*=.1;p.vx*=.3;p.g=0;p.y=WL(p.x)-1;p.kind='float';p.life=Math.max(p.life,4);p.max=p.life}
    if(p.kind==='float'){p.y=WL(p.x)-1;p.x-=dt*6}
    if((p.kind==='water'||p.kind==='drop'||p.kind==='ichor')&&p.vy>0&&p.y>WL(p.x)+2)p.on=false}
  for(let i=shots.length-1;i>=0;i--){const s=shots[i];s.e+=dt;if(s.ti>=0){const tp=TS[s.ti].tip;s.x1=tp.x;s.y1=tp.y}if(s.e>=s.dur){hitArm(s);shots.splice(i,1)}}
  if(bolt){bolt.life-=dt*2.2;if(bolt.life<=0)bolt=null}
  flash=Math.max(0,flash-dt*2.2);shake=Math.max(0,shake-dt*3);
  if(!RM&&B.state!=='SILENT'&&Math.random()<dt*(.02+V.storm*.06))bolt=mkBolt(B.state==='KRAKEN2'||B.state==='LOSS');
  // visual-only kraken pressure between market events
  const ae=atkEvery[B.state];if(ae&&!B.silent){atkT-=dt;if(atkT<=0){atkT=ae*rnd(.8,1.3);strike(false)}}
  if(Math.random()<dt*(B.state==='PEARL2'?.5:B.state==='PEARL'?.25:0))broadside();
  for(const d of rain){d.y+=d.v*dt*1.6;d.x+=d.v*dt*.35;if(d.y>1){d.y-=1;d.x=Math.random()}if(d.x>1)d.x-=1}
}
function render(){
  ctx.setTransform(DPR,0,0,DPR,0,0);
  const sky=ctx.createLinearGradient(0,0,0,H);sky.addColorStop(0,'#05080c');sky.addColorStop(.45,'#111916');sky.addColorStop(1,'#050a10');
  ctx.fillStyle=sky;ctx.fillRect(0,0,W,H);
  const sx=shake*(Math.random()-.5)*4,sy=shake*(Math.random()-.5)*3;
  ctx.setTransform(DPR*S,0,0,DPR*S,DPR*(W/2-CX*S+sx),DPR*(H/2-CY*S+sy));
  const x0=CX-W/2/S-40,x1=CX+W/2/S+40;
  drawSkyAndSea(x0,x1);
  drawUnderwater(x0,x1);
  drawKrakenBody();
  TD.forEach((d,i)=>{if(d.layer==='back')drawTentacle(i)});
  if(Q.fog[Q.lvl]>1)drawFog(x0,x1,WL0-150,.35+V.storm*.2,9);
  drawShip();
  TD.forEach((d,i)=>{if(d.layer==='front')drawTentacle(i)});
  // shots and particles
  shots.forEach(s=>{const f=s.e/s.dur,x=lerp(s.x0,s.x1,f),y=lerp(s.y0,s.y1,f)-Math.sin(f*Math.PI)*60;ctx.strokeStyle='rgba(255,200,120,.35)';ctx.lineWidth=2;line(x,y,x-12,y+3);ctx.fillStyle='#0c0c0c';ctx.beginPath();ctx.arc(x,y,3.4,0,7);ctx.fill()});
  for(const p of pool){if(!p.on)continue;const a=clamp(p.life/p.max,0,1);
    if(p.kind==='smoke'){ctx.fillStyle='rgba(150,150,148,'+a*.28+')';ctx.beginPath();ctx.arc(p.x,p.y,p.r,0,7);ctx.fill()}
    else if(p.kind==='spark'){ctx.fillStyle='rgba(255,210,120,'+a+')';ctx.beginPath();ctx.arc(p.x,p.y,p.r,0,7);ctx.fill()}
    else if(p.kind==='ichor'){ctx.fillStyle='rgba(70,10,24,'+a+')';ctx.beginPath();ctx.arc(p.x,p.y,p.r,0,7);ctx.fill()}
    else if(p.kind==='wood'||p.kind==='float'){ctx.save();ctx.translate(p.x,p.y);ctx.rotate(p.a);ctx.fillStyle='rgba(62,42,24,'+Math.min(1,a*2)+')';ctx.fillRect(-p.r*1.4,-1.4,p.r*2.8,2.8);ctx.restore()}}
  drawMurk(x0,x1);
  drawEyes();
  drawSurface(x0,x1);
  for(const p of pool){if(!p.on||(p.kind!=='water'&&p.kind!=='drop'))continue;const a=clamp(p.life/p.max,0,1);ctx.fillStyle='rgba(215,235,240,'+a*.8+')';ctx.beginPath();ctx.arc(p.x,p.y,p.r,0,7);ctx.fill()}
  // muzzle flashes
  ctx.save();ctx.globalCompositeOperation='lighter';
  DECKGUNS.forEach(g=>{if(g.fl<=0)return;const m=gunMuzzle(g);const gr=ctx.createRadialGradient(m.x,m.y,0,m.x,m.y,60*g.fl+10);gr.addColorStop(0,'rgba(255,240,200,'+g.fl+')');gr.addColorStop(.3,'rgba(255,170,70,'+g.fl*.6+')');gr.addColorStop(1,'rgba(255,150,60,0)');ctx.fillStyle=gr;ctx.beginPath();ctx.arc(m.x,m.y,60*g.fl+10,0,7);ctx.fill()});
  ctx.restore();
  if(Q.fog[Q.lvl]>0)drawFog(x0,x1,WL0-70,.28+V.storm*.25+(B.state==='SILENT'?.3:0),16);
  // screen-space weather and grade
  ctx.setTransform(DPR,0,0,DPR,0,0);
  const nr=Math.round(Q.rain[Q.lvl]*(.35+V.storm*.65+V.tension*.3));
  ctx.strokeStyle='rgba(180,200,215,.22)';ctx.lineWidth=1;ctx.beginPath();
  for(let i=0;i<Math.min(nr,rain.length);i++){const d=rain[i],x=d.x*W,y=d.y*H;ctx.moveTo(x,y);ctx.lineTo(x-d.l*.3,y-d.l)}ctx.stroke();
  if(flash>0){ctx.fillStyle=(bolt&&bolt.crim)?'rgba(168,50,70,'+flash*.25+')':'rgba(210,225,240,'+flash*.18+')';ctx.fillRect(0,0,W,H)}
  const dark=.18+V.storm*.25+V.tension*.12-(V.moon>.8?.1:0);ctx.fillStyle='rgba(2,4,8,'+Math.max(0,dark)+')';ctx.fillRect(0,0,W,H);
  const vg=ctx.createRadialGradient(W/2,H*.45,Math.min(W,H)*.3,W/2,H*.5,Math.max(W,H)*.75);vg.addColorStop(0,'rgba(0,0,0,0)');vg.addColorStop(1,'rgba(0,0,0,.6)');ctx.fillStyle=vg;ctx.fillRect(0,0,W,H);
  // bottom edge fades into the chart's sea
  const fe=ctx.createLinearGradient(0,H-40,0,H);fe.addColorStop(0,'rgba(5,10,16,0)');fe.addColorStop(1,'rgba(5,10,16,.95)');ctx.fillStyle=fe;ctx.fillRect(0,H-40,W,40);
}
function frame(now){
  const dt=clamp((now-last)/1000,0,.05);last=now;
  if(visible&&!document.hidden){
    update(RM?dt*.6:dt);render();
    fps.n++;fps.t+=dt;if(fps.t>=1){fps.val=Math.round(fps.n/fps.t);fps.n=0;fps.t=0;
      if(Q.name==='auto'){if(fps.val<42){fps.low++;fps.high=0;if(fps.low>=2&&Q.lvl>0){Q.lvl--;fps.low=0;resize()}}else if(fps.val>57){fps.high++;fps.low=0;if(fps.high>=8&&Q.lvl<2&&!RM){Q.lvl++;fps.high=0;resize()}}}}
  }
  requestAnimationFrame(frame);
}
BP.scene={
  fps:()=>fps.val,quality:()=>Q.lvl,
  setQuality(n){Q.name=n;if(n!=='auto')Q.lvl={low:0,medium:1,high:2}[n];resize()},
  setVisible(v){visible=v;if(v)requestAnimationFrame(()=>resize())},
  activity(){const s=B.state;return{
    pearl:{CALM:'Crew readies the cannons',EVEN:'Swords drawn, guns run out',PEARL:'Cannons firing on the beast',PEARL2:'Coordinated volleys drive it back',KRAKEN:'Cutting at the arms on deck',KRAKEN2:'Desperate defence of the hull',RECKON:'Holding fire for the verdict',WIN:'Swords raised in victory',LOSS:'Crew regroups at the stern',SILENT:'Watching dark water'}[s],
    kraken:{CALM:'Arms stirring below',EVEN:'Arms circling the hull',PEARL:'Recoiling from cannon fire',PEARL2:'Retreating to the deep',KRAKEN:'Wrapping the hull',KRAKEN2:'Crushing the Pearl',RECKON:'Coiled and waiting',WIN:'Sinking beneath the waves',LOSS:'Final strike, then the deep',SILENT:'Lost in the fog'}[s]}}
};
new ResizeObserver(resize).observe(cv);
buildClouds();buildFog();buildKraken();initRain();resize();
document.addEventListener('visibilitychange',()=>{last=performance.now()});
requestAnimationFrame(frame);
})();
