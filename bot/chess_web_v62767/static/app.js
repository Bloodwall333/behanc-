/* Behanc chess · chess.com-style mobile board, verified Telegram identity, calm reconnects */
(()=>{'use strict';
const T=window.Telegram?.WebApp,room=new URLSearchParams(location.search).get('room');
const $=id=>document.getElementById(id),FILES='abcdefgh',VAL={p:1,n:3,b:3,r:5,q:9,k:0};
const delay=t=>new Promise(ok=>setTimeout(ok,t));
let game=null,sel=null,flipped=null,busy=false,online=true,fails=0,pending=null,drag=null,shownResult=null,dismissed='';
const avatars={};

/* ---------- api: verified on every call, retries with backoff, idempotent moves ---------- */
class ApiError extends Error{constructor(m,s){super(m);this.status=s}}
const auth=()=>T?.initData||'';
async function api(method,extra={},tries=4){
  if(!auth())throw new ApiError('Open chess from the bot button.',401);
  for(let i=0;;i++){
    const ab=new AbortController(),tm=setTimeout(()=>ab.abort(),method==='watch'?16000:10000);
    try{
      const r=await fetch('/api/'+method,{method:'POST',headers:{'Content-Type':'application/json'},cache:'no-store',signal:ab.signal,
        body:JSON.stringify({room,initData:auth(),...extra})});
      let data={};try{data=await r.json()}catch{}
      if(!r.ok)throw new ApiError(data.error||'Server unavailable',r.status);
      setOnline(true);return data;
    }catch(e){
      if([400,401,403,404,429].includes(e.status))throw e;
      setOnline(false);
      if(i>=tries-1)throw e;
      await delay(Math.min(6000,500*2**i));
    }finally{clearTimeout(tm)}
  }
}
function setOnline(ok){
  if(ok){fails=0;if(!online){online=true;$('pill').classList.remove('show');refresh()}return}
  if(++fails>=2){online=false;$('pillText').textContent='Reconnecting…';$('pill').classList.add('show')}
}
let toastT;function toast(t){const e=$('toast');e.textContent=t;e.classList.add('show');clearTimeout(toastT);toastT=setTimeout(()=>e.classList.remove('show'),2200)}

/* ---------- sound: move/capture samples, the rest layered on top; mute saved locally ---------- */
let muted=false;try{muted=localStorage.getItem('bh_chess_mute')==='1'}catch{}
let ac=null,soundPly=-1;const buf={};
function unlockAudio(){try{const AC=window.AudioContext||window.webkitAudioContext;if(!AC)return;
  if(!ac)ac=new AC();if(ac.state!=='running')ac.resume().catch(()=>{});
  for(const n of ['move','capture'])if(!(n in buf)){buf[n]=null;fetch('/sfx/'+n+'_v62820.wav',{cache:'force-cache'})
    .then(r=>{if(!r.ok)throw 0;return r.arrayBuffer()}).then(b=>ac.decodeAudioData(b)).then(b=>buf[n]=b).catch(()=>{delete buf[n]})}
  }catch{}}
function sample(n,at=0,vol=.5){const b=buf[n];if(!b)return tone(n==='capture'?220:330,at,.07,.12);
  const s=ac.createBufferSource(),g=ac.createGain();s.buffer=b;g.gain.value=vol;s.connect(g);g.connect(ac.destination);s.start(ac.currentTime+at)}
function tone(f,at,len,vol,type='sine'){const o=ac.createOscillator(),g=ac.createGain(),t=ac.currentTime+at;
  o.type=type;o.frequency.setValueAtTime(f,t);g.gain.setValueAtTime(.0001,t);g.gain.exponentialRampToValueAtTime(vol,t+.012);
  g.gain.exponentialRampToValueAtTime(.0001,t+len);o.connect(g);g.connect(ac.destination);o.start(t);o.stop(t+len+.02)}
function play(kind){if(muted||!ac||ac.state!=='running')return;try{
  if(kind==='move')sample('move');
  else if(kind==='capture')sample('capture',0,.6);
  else if(kind==='castle'){sample('move');sample('move',.1,.4)}
  else if(kind==='check'){sample('move');tone(988,.05,.16,.09,'triangle');tone(1319,.11,.2,.07,'triangle')}
  else if(kind==='promote'){sample('move');[523,659,784,1047].forEach((f,i)=>tone(f,.06+i*.06,.22,.07,'triangle'))}
  else if(kind==='end'){[392,494,587].forEach((f,i)=>tone(f,i*.02,1.1,.06,'sine'));tone(784,.18,.9,.04,'triangle')}
  }catch{}}
function sanKind(san){san=String(san||'');if(/\+/.test(san))return 'check';if(/O-O/.test(san))return 'castle';
  if(/=/.test(san))return 'promote';if(/x/.test(san))return 'capture';return 'move'}
function uciKind(uci){const p=decode(game.fen),pc=p[uci.slice(0,2)]||'',to=uci.slice(2,4);
  if(uci[4])return 'promote';if(pc.toLowerCase()==='k'&&Math.abs(FILES.indexOf(uci[0])-FILES.indexOf(to[0]))===2)return 'castle';
  if(p[to]||pc.toLowerCase()==='p'&&uci[0]!==to[0])return 'capture';return 'move'}
function muteUi(){$('mute').classList.toggle('off',muted);$('muteL').textContent=muted?'Muted':'Sound'}
function setMute(m){muted=m;try{localStorage.setItem('bh_chess_mute',m?'1':'0')}catch{}
  muteUi();if(!m){unlockAudio();play('move')}}
document.addEventListener('pointerdown',unlockAudio,{passive:true});

/* ---------- board model ---------- */
function decode(fen){const out={},rows=fen.split(' ')[0].split('/');
  rows.forEach((row,r)=>{let c=0;for(const ch of row){if(/\d/.test(ch))c+=+ch;else{out[FILES[c]+(8-r)]=ch;c++}}});return out}
const me=()=>T?.initDataUnsafe?.user?.id||game?.viewer_id||null;
const isWhite=p=>p===p.toUpperCase();
function mySide(){if(!game)return null;const u=me();if(u===game.white_id)return 'white';if(u===game.black_id)return 'black';return null}
function myTurn(){return !!game&&!game.result&&(game.mode==='engine'||game.mode==='pvp'&&game.black_id)&&mySide()===game.turn&&!game.undo_by}
function sqXY(name){let c=FILES.indexOf(name[0]),r=8-+name[1];if(flipped){c=7-c;r=7-r}return [c,r]}
function sqAt(x,y){const b=$('wrap').getBoundingClientRect(),s=b.width/8;let c=Math.floor((x-b.left)/s),r=Math.floor((y-b.top)/s);
  if(c<0||c>7||r<0||r>7)return null;if(flipped){c=7-c;r=7-r}return FILES[c]+(8-r)}

/* ---------- layout: biggest square board the viewport allows ---------- */
function layout(){const st=document.querySelector('.stage').getBoundingClientRect();
  const bs=Math.floor(Math.min(innerWidth,st.height-112));document.documentElement.style.setProperty('--bs',Math.max(200,bs)+'px')}
addEventListener('resize',layout);T?.onEvent?.('viewportChanged',layout);

/* ---------- rendering ---------- */
function buildSquares(){const b=$('board');b.replaceChildren();
  for(let r=0;r<8;r++)for(let c=0;c<8;c++){const d=document.createElement('div');b.append(d)}}
function paintSquares(){
  const sq=[...$('board').children],last=game?.last_move?.uci||'',legal=sel&&game?.legal?.[sel]||[],pcs=decode(game.fen);
  let checkSq=null;if(game.check){const k=game.turn==='white'?'K':'k';checkSq=Object.keys(pcs).find(n=>pcs[n]===k)}
  sq.forEach((d,i)=>{let c=i%8,r=Math.floor(i/8);if(flipped){c=7-c;r=7-r}const n=FILES[c]+(8-r);
    d.className='sq '+((c+r)%2?'d':'l');d.dataset.sq=n;
    if(last&&(n===last.slice(0,2)||n===last.slice(2,4)))d.classList.add('last');
    if(n===sel)d.classList.add('sel');
    if(legal.some(t=>t.slice(0,2)===n))d.classList.add(pcs[n]?'ring':'dot');
    if(n===checkSq)d.classList.add('check');
    d.replaceChildren();
    if(i%8===0){const e=document.createElement('span');e.className='co rk';e.textContent=n[1];d.append(e)}
    if(i>=56){const e=document.createElement('span');e.className='co fl';e.textContent=n[0];d.append(e)}
  })}
function placePieces(pcs,animate){
  const layer=$('pieces'),old=new Map([...layer.children].map(e=>[e.dataset.sq,e]));
  const from=animate?.slice(0,2),to=animate?.slice(2,4);layer.replaceChildren();
  for(const [n,p] of Object.entries(pcs)){const e=document.createElement('div');e.className='pc';e.dataset.sq=n;
    e.style.backgroundImage=`url(/pieces/${isWhite(p)?'w':'b'}${p.toUpperCase()}.svg)`;
    const [c,r]=sqXY(n);e.style.left=c*12.5+'%';e.style.top=r*12.5+'%';layer.append(e);
    if(n===to&&from&&old.has(from)){const [c0,r0]=sqXY(from),s=$('wrap').clientWidth/8;
      e.classList.add('still');e.style.transform=`translate(${(c0-c)*s}px,${(r0-r)*s}px)`;e.getBoundingClientRect();
      e.classList.remove('still');e.style.transform=''}}
}
function captured(pcs){const start={p:8,n:2,b:2,r:2,q:1},have={};for(const p of Object.values(pcs))have[p]=(have[p]||0)+1;
  const lost=c=>Object.keys(start).flatMap(k=>{const key=c==='w'?k.toUpperCase():k;return Array(Math.max(0,start[k]-(have[key]||0))).fill(k)});
  const wl=lost('w'),bl=lost('b'),sum=a=>a.reduce((s,k)=>s+VAL[k],0);return {byWhite:bl,byBlack:wl,diff:sum(bl)-sum(wl)}}
function capRow(el,list,color,adv){el.replaceChildren();let prev='';
  for(const k of ['q','r','b','n','p'].flatMap(k=>list.filter(x=>x===k))){const i=document.createElement('img');i.src=`/pieces/${color}${k.toUpperCase()}.svg`;i.alt='';if(color==='b')i.classList.add('bk');if(prev&&prev!==k)i.classList.add('gap');prev=k;el.append(i)}
  if(adv>0){const d=document.createElement('span');d.className='d';d.textContent='+'+adv;el.append(d)}}
const initials=n=>String(n||'?').replace(/^@/,'').split(/\s+/).filter(Boolean).slice(0,2).map(w=>[...w][0]).join('').toUpperCase()||'?';
function setAvatar(el,side){
  const id=game[side+'_id'],name=game[side+'_name'];el.textContent=initials(name);
  const a=avatars[side];if(a&&a.id===id&&a.url){el.style.backgroundImage=`url(${a.url})`;el.classList.add('img');return}
  el.style.backgroundImage='';el.classList.remove('img');
  if(!(id>0)||a&&a.id===id)return;avatars[side]={id};
  fetch(`/avatar/${room}/${side}`,{headers:{'X-Init-Data':auth()},cache:'default'}).then(r=>r.ok?r.blob():null)
    .then(b=>{if(b&&avatars[side].id===id){avatars[side].url=URL.createObjectURL(b);if(/^res/.test($('sheet').dataset.k||''))$('sheet').dataset.k='';render()}}).catch(()=>{avatars[side]=null});
}
function bar(pos,side){
  const S=pos==='top'?'Top':'Bot',cap=captured(decode(game.fen));
  $('n'+S).textContent=game[side+'_name']||'—';
  const r=game[side+'_rating'],eng=side==='black'&&game.mode==='engine';
  $('r'+S).textContent=eng?'engine':r?String(r):'';
  setAvatar($('av'+S),side);
  capRow($('c'+S),side==='white'?cap.byWhite:cap.byBlack,side==='white'?'b':'w',side==='white'?cap.diff:-cap.diff);
  const on=!game.result&&game.mode!=='select'&&game.turn===side&&!(game.mode==='pvp'&&!game.black_id);
  $('bar'+S).classList.toggle('on',on);
  $('t'+S).textContent=on?(mySide()===side?'Your move':eng?'Thinking':'To move'):'';
}
function strip(){const s=$('strip');s.replaceChildren();
  if(!game.moves.length){const e=document.createElement('span');e.className='e';e.textContent='No moves yet';s.append(e);return}
  game.moves.forEach((m,i)=>{if(i%2===0){const n=document.createElement('span');n.className='no';n.textContent=(i/2+1)+'.';s.append(n)}
    const e=document.createElement('span');e.textContent=m.san;if(i===game.moves.length-1)e.className='cur';s.append(e)});
  s.scrollLeft=s.scrollWidth}
function render(anim){
  if(!game)return;if(flipped===null)flipped=mySide()==='black';
  const bottom=flipped?'black':'white',top=flipped?'white':'black';
  paintSquares();placePieces(decode(game.fen),anim);bar('top',top);bar('bot',bottom);strip();
  $('mode').textContent=game.mode==='engine'?'vs engine':game.mode==='pvp'?'rated · pvp':'';
  const playing=!game.result&&game.mode!=='select'&&!!mySide();
  $('undo').disabled=!playing||!game.moves.length;$('resign').disabled=!playing||!game.moves.length&&game.mode==='pvp'&&!game.black_id;
  $('draw').disabled=!playing||game.mode!=='pvp'||!game.black_id||game.draw_by===me();
  sheets();
}

/* ---------- sheets (modals) ---------- */
function sheet(nodes){$('sheet').replaceChildren(Object.assign(document.createElement('div'),{className:'grab'}),...nodes);$('overlay').classList.remove('hidden')}
function hide(){$('overlay').classList.add('hidden');$('sheet').dataset.k=''}
const el=(tag,cls,text)=>{const e=document.createElement(tag);if(cls)e.className=cls;if(text!=null)e.textContent=text;return e};
function buttons(list){const w=el('div','btns');for(const [t,fn,p] of list){const b=el('button','btn'+(p?' primary':''),t);b.onclick=fn;w.append(b)}return w}
function show(key,title,text,list,extra=[]){if($('sheet').dataset.k===key&&!$('overlay').classList.contains('hidden'))return;
  sheet([el('h2','',title),...(text?[el('p','',text)]:[]),...extra,buttons(list)]);$('sheet').dataset.k=key}
function playerCard(side,win){const p=el('div','p'+(win?' win':'')),a=el('div','av');a.style.backgroundImage='';
  const av=avatars[side];a.textContent=initials(game[side+'_name']);if(av?.url){a.style.backgroundImage=`url(${av.url})`;a.classList.add('img')}
  const d=game.rating_delta?.[side],r=game[side+'_rating'],pr=el('div','pr');
  if(r&&!(side==='black'&&game.mode==='engine')){pr.textContent=r+' ';if(d!=null){const s=el('span',d>=0?'up':'dn',(d>=0?'+':'−')+Math.abs(d));pr.append(s)}}
  p.append(a,el('div','pn',game[side+'_name']||'—'),pr);return p}
function reason(){const none=!Object.keys(game.legal||{}).length;
  if(game.result==='1/2-1/2')return none?'by stalemate':'by agreement';return none&&game.check?'by checkmate':'by resignation'}
function sheets(){
  const u=me(),side=mySide();
  if(game.result){
    if(dismissed===game.id+game.result)return hide();
    const w=game.result==='1-0'?'white':game.result==='0-1'?'black':null;
    const title=!w?'Draw':side===w?'You won':side?'You lost':(game[w+'_name']+' won');
    const vs=el('div','vs');vs.append(playerCard('white',w==='white'),el('div','x',game.result==='1/2-1/2'?'½–½':game.result.replace('-','–')),playerCard('black',w==='black'));
    return show('res'+game.result+(game.rating_delta?1:0),title,reason(),[['Close',()=>{dismissed=game.id+game.result;hide()},true]],[vs]);
  }
  if(game.mode==='select'){
    if(u===game.owner_id)return show('mode','New game','Play a member of the group or the engine.',[['Play a member',()=>act('create',{mode:'pvp'}),true],['Play the engine',()=>act('create',{mode:'engine'})]]);
    return show('wait-mode','Waiting',`${game.white_name} is choosing the game.`,[]);
  }
  if(game.mode==='pvp'&&!game.black_id){
    if(game.can_accept)return show('accept','Chess challenge',`${game.white_name} challenged you. You play black.`,[['Accept',()=>act('accept'),true],['Not now',hide]]);
    if(u===game.owner_id)return show('wait-opp','Waiting for opponent','The game starts as soon as your challenge is accepted.',[]);
    return show('private','Private challenge','This invitation is for another player.',[]);
  }
  if(game.undo_by&&game.undo_by!==u&&side)return show('undo'+game.version,'Takeback requested','Your opponent wants to undo the last move.',[['Accept',()=>act('undo_answer',{accept:true,version:game.version}),true],['Decline',()=>act('undo_answer',{accept:false,version:game.version})]]);
  if(game.draw_by&&game.draw_by!==u&&side)return show('draw'+game.version,'Draw offered','Your opponent offers a draw.',[['Accept draw',()=>act('draw_answer',{accept:true,version:game.version}),true],['Decline',()=>act('draw_answer',{accept:false,version:game.version})]]);
  if(!['promo','confirm'].includes($('sheet').dataset.k))hide();
}

/* ---------- input: tap and drag ---------- */
function targets(from){return game?.legal?.[from]||[]}
function tryMove(from,to){const ch=targets(from).filter(t=>t.slice(0,2)===to);if(!ch.length)return false;
  sel=null;if(ch.length>1){promo(from,to);return true}submit(from+to);return true}
function promo(from,to){const c=mySide()==='white'?'w':'b',w=el('div','promo');
  for(const k of ['q','r','b','n']){const b=el('button');b.style.backgroundImage=`url(/pieces/${c}${k.toUpperCase()}.svg)`;b.onclick=()=>{hide();submit(from+to+k)};w.append(b)}
  sheet([el('h2','','Promote'),w,buttons([['Cancel',()=>{hide();render()}]])]);$('sheet').dataset.k='promo'}
function mine(n){const p=decode(game.fen)[n];return p&&(isWhite(p)?'white':'black')===game.turn}
const wrap=$('wrap');
wrap.addEventListener('pointerdown',e=>{
  if(!myTurn()||busy)return;const n=sqAt(e.clientX,e.clientY);if(!n)return;
  if(sel&&n!==sel&&tryMove(sel,n))return;
  if(mine(n)&&targets(n).length){sel=n;paintSquares();const pc=$('pieces').querySelector(`[data-sq="${n}"]`);
    drag={n,pc,x:e.clientX,y:e.clientY,moved:false};wrap.setPointerCapture(e.pointerId)}
  else{sel=null;paintSquares()}
});
wrap.addEventListener('pointermove',e=>{if(!drag)return;const dx=e.clientX-drag.x,dy=e.clientY-drag.y;
  if(!drag.moved&&Math.hypot(dx,dy)<6)return;drag.moved=true;drag.pc?.classList.add('drag');
  if(drag.pc)drag.pc.style.transform=`translate(${dx}px,${dy}px)`;
  const h=sqAt(e.clientX,e.clientY);document.querySelectorAll('.sq.hover').forEach(s=>s.classList.remove('hover'));
  if(h&&targets(drag.n).some(t=>t.slice(0,2)===h))document.querySelector(`.sq[data-sq="${h}"]`)?.classList.add('hover')});
function endDrag(e){if(!drag)return;const d=drag;drag=null;document.querySelectorAll('.sq.hover').forEach(s=>s.classList.remove('hover'));
  if(!d.moved)return;const to=sqAt(e.clientX,e.clientY);
  if(d.pc){d.pc.classList.remove('drag');d.pc.classList.add('still')}
  if(to&&to!==d.n&&tryMove(d.n,to))return;
  if(d.pc){d.pc.style.transform='';d.pc.getBoundingClientRect();d.pc.classList.remove('still')}}
wrap.addEventListener('pointerup',endDrag);wrap.addEventListener('pointercancel',endDrag);

/* ---------- actions ---------- */
function optimistic(uci){const p=decode(game.fen),from=uci.slice(0,2),to=uci.slice(2,4),pc=p[from];delete p[from];
  p[to]=uci[4]?(isWhite(pc)?uci[4].toUpperCase():uci[4]):pc;
  if(pc.toLowerCase()==='k'&&Math.abs(FILES.indexOf(from[0])-FILES.indexOf(to[0]))===2){const r=to[1],k=to[0]==='g';const rf=(k?'h':'a')+r,rt=(k?'f':'d')+r;p[rt]=p[rf];delete p[rf]}
  if(pc.toLowerCase()==='p'&&from[0]!==to[0]&&!decode(game.fen)[to])delete p[to[0]+from[1]];
  return p}
async function submit(uci){
  if(busy)return;const mid=Math.random().toString(36).slice(2)+Date.now().toString(36);
  play(uciKind(uci));soundPly=game.moves.length+1;
  const ghost=optimistic(uci),dragged=$('pieces').querySelector('.pc.still');
  game={...game,legal:{},last_move:{uci}};paintSquares();placePieces(ghost,dragged?null:uci);T?.HapticFeedback?.selectionChanged?.();
  pending={uci,mid,version:game.version};await act('move',{uci,mid,version:pending.version},true);pending=null}
async function act(method,extra={},keepSheet=false){
  if(busy)return;busy=true;if(!keepSheet)hide();
  try{apply(await api(method,extra,method==='move'?6:3))}
  catch(e){if(e.status===400&&/updated/i.test(e.message)){toast('Board updated');await refresh(true)}
    else if(e.status===401)return fatal();else{toast(e.message||'Action failed');await refresh(true)}}
  finally{busy=false}}
function apply(next){if(!next||!next.fen)return;const prev=game;game=next;
  const anim=prev&&next.moves.length>prev.moves.length&&next.last_move?next.last_move.uci:null;
  render(anim);
  const n=next.moves.length;
  if(prev&&n>prev.moves.length){const san=next.moves[n-1]?.san;
    if(n!==soundPly)play(sanKind(san));else if(/[+#]/.test(san||''))play('check');soundPly=n}
  if(prev&&next.result&&!prev.result)setTimeout(()=>play('end'),n>(prev.moves.length)?260:0);
  if(prev&&next.moves.length>prev.moves.length&&mySide()&&next.turn===mySide())T?.HapticFeedback?.impactOccurred?.('light')}
async function refresh(force){if(busy&&!force)return;try{apply(await api('state',{},2))}catch(e){if(e.status===401||e.status===403)fatal()}}
function fatal(){show('fatal','Open chess from Telegram','Your session could not be verified. Reopen the game from the bot button.',[])}

$('mute').onclick=()=>setMute(!muted);muteUi();
$('flip').onclick=()=>{flipped=!flipped;sel=null;render()};
$('undo').onclick=()=>{const pvp=game.mode==='pvp';show('confirm',pvp?'Request a takeback?':'Take back?',pvp?'Your opponent must approve.':'Undo your last move and the engine reply.',
  [[pvp?'Request takeback':'Take back',()=>act('undo',{version:game.version}),true],['Cancel',hide]])};
$('draw').onclick=()=>show('confirm','Offer a draw?','Your opponent can accept or decline.',[['Offer draw',()=>act('draw',{version:game.version}).then(()=>toast('Draw offered')),true],['Cancel',hide]]);
$('resign').onclick=()=>show('confirm','Resign this game?','This ends the game and counts as a loss.',[['Resign',()=>act('resign',{version:game.version}),true],['Cancel',hide]]);

/* ---------- live sync: long-poll with backoff, resync on focus ---------- */
async function watch(){let back=0;
  for(;;){
    if(document.visibilityState!=='visible'||busy||!game||game.result){await delay(500);continue}
    try{const n=await api('watch',{version:game.version},1);back=0;if(!busy&&(n.version!==game.version||n.black_id!==game.black_id))apply(n)}
    catch(e){if(e.status===401)return fatal();back=Math.min(5,back+1);await delay(Math.min(10000,600*2**back))}
  }}
document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')refresh()});
addEventListener('focus',()=>refresh());addEventListener('online',()=>refresh());

if(T){T.ready();T.expand();T.setHeaderColor?.('#120709');T.setBackgroundColor?.('#120709');T.setBottomBarColor?.('#120709');T.disableVerticalSwipes?.()}
buildSquares();layout();
if(!room||!/^[a-f0-9]{16}$/.test(room))show('bad','Invitation not found','Open the latest chess invitation from the group.',[]);
else (async()=>{for(let i=0;i<15&&!auth();i++)await delay(150);
  for(let i=0;!game;i++){try{apply(await api('state',{},3))}catch(e){if([401,403,404].includes(e.status)||e.status===400)
    {if(e.status===401)return fatal();return show('err','Game unavailable',e.message,[])}await delay(Math.min(8000,1000*2**i))}}
  watch()})();
})();
