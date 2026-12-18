/* chess · verified identity on the server, reconnect and player names */
(()=>{'use strict';
const T=window.Telegram?.WebApp,params=new URLSearchParams(location.search),room=params.get('room');
const $=id=>document.getElementById(id),files='abcdefgh';
const symbols=Object.fromEntries(Object.entries({P:'♟',N:'♞',B:'♝',R:'♜',Q:'♛',K:'♚'}).flatMap(([k,v])=>[[k,v+'\uFE0E'],[k.toLowerCase(),v+'\uFE0E']]));let animated='';
function initials(n){return String(n||'?').replace(/^@/,'').split(/\s+/).filter(Boolean).slice(0,2).map(w=>w[0]).join('').toUpperCase()||'?'}
let game=null,sel=null,flipped=false,busy=false,loading=false;
const delay=t=>new Promise(ok=>setTimeout(ok,t));
function sentence(v){if(typeof v!=='string')return v;if(game&&[game.white_name,game.black_name].some(n=>n&&v.startsWith(n)))return v;return v.replace(/^(\s*)([a-zà-öø-ÿ])/,(_,w,c)=>w+c.toUpperCase());}
function buttonTone(label,primary){const k=String(label).toLowerCase();if(/\b(accept|confirm|join|start|save|yes|play)\b/.test(k)&&primary)return 'success';if(/\b(resign|cancel|delete|remove|decline|stop|quit|no|not now)\b/.test(k))return 'warn';return 'primary';}
function hide(){$('overlay').classList.add('hidden')}
function modal(title,detail,actions){
  $('modalTitle').textContent=sentence(title);$('modalText').textContent=sentence(detail);
  $('modalActions').replaceChildren();
  for(const [label,fn,primary] of actions){
    const b=document.createElement('button');b.className='btn '+buttonTone(label,primary);b.textContent=sentence(label);
    b.onclick=fn;$('modalActions').append(b);
  }
  $('overlay').classList.remove('hidden');
}
function statusInfo(title,details){modal(title,details,[])}
class ApiError extends Error{constructor(message,status){super(message);this.status=status}}
function authData(){return T?.initData||''}
async function api(method,extra={}){
  const data=authData();
  if(!data)throw new ApiError('open chess from the latest button in your bot private chat.',401);
  for(let attempt=0;attempt<3;attempt++){
    const abort=new AbortController(),timer=setTimeout(()=>abort.abort(),14000);
    try{
      const reply=await fetch('/api/'+method,{
        method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({room,initData:authData(),...extra}),
        cache:'no-store',signal:abort.signal
      });
      const payload=await reply.json();
      if(!reply.ok)throw new ApiError(payload.error||'Request unavailable',reply.status);
      return payload;
    }catch(e){
      // Never retry a rejected signature; retries must not circumvent authentication.
      if(e.status===401||e.status===403||e.status===400)throw e;
      if(attempt===2)throw e;
      await delay(350*(attempt+1));
    }finally{clearTimeout(timer)}
  }
}
function showFailure(e){
  if(e.status===401||e.status===403){
    statusInfo('open through telegram',
      'your telegram session could not be verified. close this window and open a fresh invitation.');
  }else{
    modal('connection interrupted','the server could not be reached. retry or reopen a fresh invitation in the bot.',[[
      'retry',()=>{hide();refresh()},true
    ]]);
  }
}
function decodeFen(fen){
  const data={};const ranks=fen.split(' ')[0].split('/');
  for(let r=0;r<8;r++){let col=0;for(const p of ranks[r]){
    if(p>='1'&&p<='8')col+=Number(p);else{data[files[col]+(8-r)]=p;col++}
  }}return data;
}
function currentId(){return T?.initDataUnsafe?.user?.id||null}
function render(){
  if(!game)return;
  const pieces=decodeFen(game.fen),board=$('board');board.replaceChildren();
  const ranks=flipped?[1,2,3,4,5,6,7,8]:[8,7,6,5,4,3,2,1];
  const cols=flipped?[...files].reverse():[...files];
  const last=game.last_move?.uci||'';
  for(let r=0;r<8;r++)for(let c=0;c<8;c++){
    const name=cols[c]+ranks[r],piece=pieces[name],sq=document.createElement('button');
    sq.type='button';sq.className='sq '+(((files.indexOf(name[0])+Number(name[1]))%2)?'dark':'light');
    if(last&&(name===last.slice(0,2)||name===last.slice(2,4)))sq.classList.add('last');
    if(sel===name)sq.classList.add('selected');
    if(sel&&game.legal?.[sel]?.some(to=>to.slice(0,2)===name))sq.classList.add(piece?'capture':'target');
    sq.setAttribute('aria-label',name+(piece?' '+piece:''));
    if(piece){const node=document.createElement('span');node.className='piece '+(piece===piece.toUpperCase()?'white':'black');node.textContent=symbols[piece];sq.append(node)}
    if(c===7||r===7){const axis=document.createElement('span');axis.className='coord';axis.textContent=c===7?String(ranks[r]):cols[c];sq.append(axis)}
    sq.dataset.sq=name;sq.onclick=()=>selectSquare(name,piece);board.append(sq);
  }
  const finished=!!game.result;
  $('status').textContent=sentence(finished?'match finished':game.mode==='select'?'choose a mode':game.mode==='pvp'&&!game.black_id?'waiting for opponent':game.turn==='white'?'white to move':'black to move');
  $('players').textContent=finished?'':(game.mode==='engine'?'vs engine':game.mode==='pvp'?'pvp':'');
  $('nWhite').textContent=game.white_name;$('nBlack').textContent=game.black_name;
  $('avWhite').textContent=initials(game.white_name);$('avBlack').textContent=initials(game.black_name);
  $('pWhite').classList.toggle('on',!finished&&game.turn==='white'&&game.mode!=='select');
  $('pBlack').classList.toggle('on',!finished&&game.turn==='black'&&game.mode!=='select');
  $('pBlack').style.order=flipped?3:1;$('pWhite').style.order=flipped?1:3;
  if(last&&last!==animated){animated=last;const from=board.querySelector(`[data-sq="${last.slice(0,2)}"]`),to=board.querySelector(`[data-sq="${last.slice(2,4)}"]`),p=to?.querySelector('.piece');
    if(from&&p){const a=from.getBoundingClientRect(),b=to.getBoundingClientRect();p.style.transition='none';p.style.transform=`translate(${a.left-b.left}px,${a.top-b.top}px)`;p.getBoundingClientRect();p.style.transition='';p.style.transform=''}}
  $('turn').textContent=finished?game.result:(game.mode==='select'?'Live':game.turn==='white'?'White to move':'Black to move');
  $('undo').disabled=!game.moves?.length||finished;$('resign').disabled=game.mode==='select'||finished;
  $('count').textContent=Math.ceil(game.moves.length/2)+' moves';
  const history=$('moves');history.replaceChildren();
  if(!game.moves.length){const n=document.createElement('div');n.className='empty';n.textContent='Awaiting the first move.';history.append(n)}
  game.moves.forEach((m,i)=>{const span=document.createElement('span');span.textContent=(i%2===0?`${Math.floor(i/2)+1}.  `:'')+m.san;history.append(span)});
  if(finished){
    $('hint').textContent=sentence(game.result_message||'The match has finished.');
    modal('match finished',game.result_message||'the match has finished.',[['Close',hide,true]]);
  }else if(game.mode==='select'){
    if(currentId()===game.owner_id)modal('choose your match','play against a member or the local chess engine.',[
      ['player vs player',()=>changeMode('pvp'),true],['play vs engine',()=>changeMode('engine'),false]
    ]);
    else statusInfo('waiting for player',`${game.white_name} is choosing the game mode.`);
    $('hint').textContent='Choose PvP or play vs engine.';
  }else if(game.mode==='pvp'&&!game.black_id){
    $('hint').textContent=`${game.white_name} challenged ${game.black_name}.`;
    if(game.can_accept)modal('pvp invitation',`${game.white_name} has challenged you to a chess match. Play as Black?`,[
      ['accept challenge',()=>accept(),true],['not now',hide,false]
    ]);
    else if(currentId()===game.owner_id)statusInfo('awaiting opponent',`${game.black_name} must accept the invitation.`);
    else statusInfo('private challenge','This invitation is reserved for the invited player.');
  }else if(game.undo_by&&game.undo_by!==currentId()){
    $('hint').textContent=`${game.white_name} vs ${game.black_name} · Takeback requested.`;
    modal('undo requested','your opponent wants to undo the last move.',[
      ['accept',()=>undoAnswer(true),true],['decline',()=>undoAnswer(false),false]
    ]);
  }else{
    $('hint').textContent=game.check?'Check · defend your king.':`${game.white_name} vs ${game.black_name} · Select a piece to move.`;
    hide();
  }
}
function myTurn(){const uid=currentId();return game?.mode==='engine'?
 uid===game.white_id&&game.turn==='white':
 (game?.turn==='white'?uid===game?.white_id:uid===game?.black_id)}
function selectSquare(name,piece){
  mg20UnlockAudio();
  if(!game||busy||!myTurn()||game.result)return;
  if(sel&&game.legal?.[sel]?.some(t=>t.slice(0,2)===name)){
    const choices=game.legal[sel].filter(t=>t.slice(0,2)===name),from=sel;sel=null;
    if(choices.length>1){
      modal('promote pawn','choose a piece.',choices.map(to=>[
        {q:'queen',r:'rook',b:'bishop',n:'knight'}[to.slice(2)]||'queen',
        ()=>submitMove(from+name+to.slice(2)),to.endsWith('q')
      ]));
    }else submitMove(from+name+(choices[0]?.slice(2)||''));return;
  }
  sel=piece&&(game.turn==='white'?piece===piece.toUpperCase():piece===piece.toLowerCase())&&game.legal?.[name]?name:null;
  render();
}
async function act(method,extra={}){
  if(busy)return;busy=true;
  try{sel=null;mg20RenderState(await api(method,extra))}
  catch(e){if(e.status===400&&String(e.message).includes('updated'))await refresh();else showFailure(e)}
  finally{busy=false}
}
async function submitMove(uci){hide();await act('move',{uci,version:game.version})}
async function changeMode(mode){await act('create',{mode})}
async function accept(){await act('accept')}
async function undoAnswer(accept){await act('undo_answer',{accept,version:game.version})}
async function refresh(){
  if(loading)return;loading=true;
  try{mg20RenderState(await api('state'))}
  catch(e){showFailure(e)}finally{loading=false}
}
$('flip').onclick=()=>{flipped=!flipped;render()};
$('undo').onclick=()=>{
  if(!game)return;
  const pvp=game.mode==='pvp';
  modal(pvp?'request undo?':'take back moves?',pvp?'your opponent must approve the takeback.':'undo the last exchange.',[
    [pvp?'request undo':'undo',()=>act('undo',{version:game.version}),true],['cancel',hide,false]
  ]);
};
$('resign').onclick=()=>{if(!game)return;modal('resign this game?','this action is permanent.',[
  ['resign game',()=>act('resign',{version:game.version}),true],['cancel',hide,false]
])};
if(T){T.ready();T.expand();T.setHeaderColor?.('#08090b');T.setBackgroundColor?.('#08090b');try{T.requestFullscreen?.()}catch{}}
if(!room||!/^[a-f0-9]{16}$/.test(room))statusInfo('invalid invitation','open the latest chess invitation from the group.');
else{
  statusInfo('connecting to chess','verifying your telegram session…');
  // WebView initData is sometimes injected shortly after the script is loaded.
  (async()=>{for(let i=0;i<12&&!authData();i++)await delay(180);await refresh()})();
}
setInterval(()=>{
  if(busy||loading||!game||game.result||document.visibilityState!=='visible')return;
  api('state').then(s=>{if(s.version!==game.version||s.white_name!==game.white_name||s.black_name!==game.black_name){mg20RenderState(s)}}).catch(()=>{});
},7000);

  /* MG20_CHESS_MUSIC_62820 */
/* MG20: near-real-time chess with bounded long-poll; no duplicate moves. */
let mg20WatchStarted=false,mg20WatchSupported=true,mg20Audio=null,mg20AudioBuffers={},mg20AudioRequested=new Set();
function mg20UnlockAudio(){
  try{
    const AC=window.AudioContext||window.webkitAudioContext;
    if(!AC)return;
    if(!mg20Audio)mg20Audio=new AC();
    if(mg20Audio.state!=='running')mg20Audio.resume().catch(()=>{});
    for(const name of ['move','capture']){
      if(mg20AudioBuffers[name]||mg20AudioRequested.has(name))continue;
      mg20AudioRequested.add(name);
      fetch('/sfx/'+name+'_v62820.wav',{cache:'force-cache'})
        .then(r=>{if(!r.ok)throw Error('sound unavailable');return r.arrayBuffer()})
        .then(b=>mg20Audio.decodeAudioData(b)).then(b=>mg20AudioBuffers[name]=b)
        .catch(()=>{mg20AudioRequested.delete(name)});
    }
  }catch(e){/* audio optional; chess remains fully functional */}
}
function mg20PlaySound(capture){
  try{
    const sound=mg20AudioBuffers[capture?'capture':'move'];
    if(!mg20Audio||mg20Audio.state!=='running')return;
    if(!sound){
      // Instant fallback for the first move while high-fidelity assets preload.
      const oscillator=mg20Audio.createOscillator(),level=mg20Audio.createGain(),now=mg20Audio.currentTime;
      oscillator.type='triangle';oscillator.frequency.setValueAtTime(capture?340:610,now);
      oscillator.frequency.exponentialRampToValueAtTime(capture?170:345,now+.075);
      level.gain.setValueAtTime(.045,now);
      level.gain.exponentialRampToValueAtTime(.001,now+.12);
      oscillator.connect(level);level.connect(mg20Audio.destination);
      oscillator.start(now);oscillator.stop(now+.125);return;
    }
    const s=mg20Audio.createBufferSource(),gain=mg20Audio.createGain();
    s.buffer=sound;gain.gain.value=.32;s.connect(gain);gain.connect(mg20Audio.destination);s.start();
  }catch(e){/* never block a move for audio */}
}
function mg20RenderState(next){
  if(!next)return;
  const previous=game;
  const oldMoves=previous?.moves?.length||0;
  const newMoves=next.moves?.length||0;
  if(previous&&newMoves>oldMoves&&next.last_move?.uci!==previous.last_move?.uci){
    const last=next.moves[newMoves-1],san=String(last?.san||'');
    mg20PlaySound(san.includes('x'));
  }
  game=next;render();
}
async function mg20WatchLoop(){
  if(mg20WatchStarted)return;mg20WatchStarted=true;
  let fails=0;
  while(true){
    if(document.visibilityState!=='visible'||busy||loading||!game||game.result){await delay(350);continue}
    if(!mg20WatchSupported){await delay(900);continue}
    try{
      const next=await api('watch',{version:game.version});
      fails=0;
      if(!busy&&!loading&&game&&(next.version!==game.version||next.black_id!==game.black_id||next.undo_by!==game.undo_by)){
        mg20RenderState(next);
      }
    }catch(e){
      if(e.status===404||e.status===400&&/Unknown action/.test(String(e.message))){mg20WatchSupported=false;break}
      fails=Math.min(5,fails+1);
      await delay(Math.min(8000,400*Math.pow(2,fails)));
    }
  }
}

document.addEventListener('pointerdown',mg20UnlockAudio,{once:true,passive:true});
mg20WatchLoop();
})();
