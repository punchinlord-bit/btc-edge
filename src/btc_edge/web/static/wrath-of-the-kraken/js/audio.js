/* audio.js — optional, synthesized (no audio files), muted by default, event-driven with cooldowns. */
(function(){
'use strict';
const BP=window.BP,bus=BP.bus,B=BP.battle;
const A=BP.audio={on:false,vol:{master:.7,amb:.5,fx:.7,set:.7},ac:null,n:{},cd:{}};
function init(){
  if(A.ac)return;
  const ac=new(window.AudioContext||window.webkitAudioContext)();A.ac=ac;
  const g=k=>{const x=ac.createGain();x.gain.value=k;return x};
  A.n.master=g(0);A.n.master.connect(ac.destination);
  for(const k of['amb','fx','set']){A.n[k]=g(A.vol[k]);A.n[k].connect(A.n.master)}
  const buf=ac.createBuffer(1,ac.sampleRate*2,ac.sampleRate),d=buf.getChannelData(0);let b=0;
  for(let i=0;i<d.length;i++){const w=Math.random()*2-1;b=(b+.02*w)/1.02;d[i]=b*3.5}
  A.noise=buf;
  const src=ac.createBufferSource();src.buffer=buf;src.loop=true;
  const lp=ac.createBiquadFilter();lp.type='lowpass';lp.frequency.value=480;
  const swell=g(.5),lfo=ac.createOscillator(),lg=g(.35);lfo.frequency.value=.11;lfo.connect(lg);lg.connect(swell.gain);
  src.connect(lp);lp.connect(swell);swell.connect(A.n.amb);src.start();lfo.start();
}
function noiseHit(dest,{f0=900,f1=120,dur=.6,peak=1,q=.7}){
  const ac=A.ac,t=ac.currentTime,s=ac.createBufferSource();s.buffer=A.noise;
  const f=ac.createBiquadFilter();f.type='lowpass';f.Q.value=q;f.frequency.setValueAtTime(f0,t);f.frequency.exponentialRampToValueAtTime(f1,t+dur);
  const g=ac.createGain();g.gain.setValueAtTime(0,t);g.gain.linearRampToValueAtTime(peak,t+.01);g.gain.exponentialRampToValueAtTime(.0001,t+dur);
  s.connect(f);f.connect(g);g.connect(dest);s.start(t,Math.random());s.stop(t+dur+.05);
}
function tone(dest,{type='sine',f=440,f1=null,dur=1,peak=.3,at=0}){
  const ac=A.ac,t=ac.currentTime+at,o=ac.createOscillator();o.type=type;o.frequency.setValueAtTime(f,t);if(f1)o.frequency.exponentialRampToValueAtTime(f1,t+dur);
  const g=ac.createGain();g.gain.setValueAtTime(0,t);g.gain.linearRampToValueAtTime(peak,t+.02);g.gain.exponentialRampToValueAtTime(.0001,t+dur);
  o.connect(g);g.connect(dest);o.start(t);o.stop(t+dur+.05);
}
const SFX={
  cannon(){noiseHit(A.n.fx,{f0:1400,f1:90,dur:.9,peak:.9});tone(A.n.fx,{f:70,f1:38,dur:.5,peak:.6})},
  slam(){noiseHit(A.n.fx,{f0:600,f1:60,dur:1.1,peak:1});tone(A.n.fx,{f:52,f1:30,dur:.8,peak:.7})},
  thunder(){noiseHit(A.n.amb,{f0:260,f1:40,dur:3.2,peak:.9,q:.4})},
  growl(){const ac=A.ac,t=ac.currentTime,f=ac.createBiquadFilter();f.type='lowpass';f.frequency.value=260;const g=ac.createGain();g.gain.setValueAtTime(0,t);g.gain.linearRampToValueAtTime(.5,t+.3);g.gain.exponentialRampToValueAtTime(.0001,t+1.9);f.connect(g);g.connect(A.n.fx);
    [48,51.5,97].forEach(fr=>{const o=ac.createOscillator();o.type='sawtooth';o.frequency.setValueAtTime(fr,t);o.frequency.linearRampToValueAtTime(fr*.82,t+1.8);o.connect(f);o.start(t);o.stop(t+2)})},
  clash(){[2100,3300,5200].forEach((f,i)=>tone(A.n.fx,{type:'triangle',f,dur:.25+i*.05,peak:.07}))},
  creak(){noiseHit(A.n.amb,{f0:700,f1:300,dur:.7,peak:.12,q:8})},
  bell(){[660,1320,1980].forEach((f,i)=>tone(A.n.set,{f,dur:2.4-i*.5,peak:.18/(i+1)}))},
  victory(){[293.7,369.9,440,587.3].forEach((f,i)=>tone(A.n.set,{type:'triangle',f,dur:1.6,peak:.16,at:i*.16}))},
  defeat(){[220,207.7,174.6,146.8].forEach((f,i)=>tone(A.n.set,{type:'triangle',f,dur:1.4,peak:.14,at:i*.28}))}
};
const COOL={cannon:.18,slam:1,thunder:2.5,growl:2,clash:.6,creak:3,bell:5,victory:6,defeat:6};
function play(k){if(!A.on||!A.ac||!SFX[k])return;const t=A.ac.currentTime;if((A.cd[k]||0)>t)return;A.cd[k]=t+COOL[k];try{SFX[k]()}catch(e){}}
A.setOn=function(v){A.on=v;if(v){init();A.ac.resume&&A.ac.resume()}if(A.ac)A.n.master.gain.setTargetAtTime(v?A.vol.master:0,A.ac.currentTime,.05)};
A.setVol=function(k,v){A.vol[k]=v;if(!A.ac)return;if(k==='master'){if(A.on)A.n.master.gain.setTargetAtTime(v,A.ac.currentTime,.05)}else A.n[k].gain.setTargetAtTime(v,A.ac.currentTime,.05)};
bus.on((e,x)=>{if(e==='sfx')play(x);else if(e==='open')play('bell');else if(e==='win')play('victory');else if(e==='loss')play('defeat')});
setInterval(()=>{if(!A.on)return;const s=B.state;if(['EVEN','KRAKEN','KRAKEN2','PEARL'].includes(s)&&Math.random()<.45)play('clash');if(Math.random()<.2)play('creak')},4500);
})();
