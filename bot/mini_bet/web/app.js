'use strict';
(() => {
  const L=window.BehancGameLogic, T=window.Telegram?.WebApp;
  if(!L){const el=document.getElementById('main');if(el)el.textContent='A interface não foi carregada completamente. Feche e abra novamente a mensagem Jogar na conversa com o bot.';return}
  const main=document.getElementById('main'), pill=document.getElementById('state'),names=document.getElementById('players'),balance=document.getElementById('balance');
  const mid=L.queryId(location.search,T?.initDataUnsafe,location.hash);
  let signed=L.signedData(T,location.search,location.hash);
  let state=null,selected='dice',stakeDraft='50',busy=false,sequence=0,failures=0,lastError='',started=false,closed=false;
  let retryTimer=null,pollTimer=null;
  if(T){try{T.ready();T.expand();T.setHeaderColor?.('#080a0f');T.setBackgroundColor?.('#080a0f')}catch(e){/* older Telegram */}}
  const make=(tag,cls,value)=>{const e=document.createElement(tag);if(cls)e.className=cls;if(value!==undefined)e.textContent=String(value);return e};
  const paragraph=(t,cls='sub')=>make('p',cls,t);
  const button=(title,action,cls='btn')=>{const b=make('button',cls,title);b.type='button';b.addEventListener('click',action);return b};
  function clear(){main.replaceChildren()}
  function tag(t){return make('div','eyelabel',t)}
  function errorScreen(title,detail,{retry=false,manual=false}={}){
    pill.textContent='Atenção';clear();const wrap=make('div','notice');wrap.append(tag('CONEXÃO / TELEGRAM'),make('h2','notice-title',title),paragraph(detail));
    if(retry)wrap.append(button('Tentar novamente',()=>load(true)));
    if(manual)wrap.append(paragraph('Volte à conversa privada do bot e toque novamente em Jogar. Não use links antigos.','small'));
    main.append(wrap);
  }
  function delay(ms){return new Promise(resolve=>setTimeout(resolve,ms))}
  function urlPath(){return '/arena/api/v1/action'}
  async function api(action,more={},timeout=18000){
    if(!mid)throw Object.assign(Error('Partida não identificada. Abra /bet novamente pelo grupo.'),{fatal:true});
    signed=L.signedData(T,location.search,location.hash)||signed;
    if(!signed)throw Object.assign(Error('O Telegram não forneceu uma sessão autenticada.'),{auth:true});
    const c=new AbortController();const timer=setTimeout(()=>c.abort(),timeout);
    try{
      const response=await fetch(urlPath(),{method:'POST',cache:'no-store',credentials:'same-origin',signal:c.signal,
        headers:{'Content-Type':'application/json','X-Telegram-Init-Data':signed},body:JSON.stringify({match:mid,action,...more})});
      let payload;try{payload=await response.json()}catch(e){throw Object.assign(Error('O servidor retornou uma resposta inválida.'),{temporary:true})}
      if(!response.ok||!payload?.ok){
        let message=String(payload?.error||'Não foi possível concluir a solicitação.');
        let auth=/assinatura|sess[aã]o|token|expirada/i.test(message);
        throw Object.assign(Error(message),{status:response.status,auth:auth||response.status===401,
         temporary:response.status===429||response.status>=500});
      }
      return payload.data;
    }catch(e){
      if(e.name==='AbortError')throw Object.assign(Error('Servidor não respondeu a tempo. A partida permanece preservada; tente sincronizar novamente.'),{temporary:true});
      if(e instanceof TypeError)throw Object.assign(Error('Não foi possível conectar ao túnel HTTPS. Verifique sua rede ou reabra Jogar na DM.'),{temporary:true});
      throw e;
    }finally{clearTimeout(timer)}
  }
  function nextRetry(e){
    failures++;lastError=e.message||'Falha de conexão';
    if(e.auth||e.fatal){errorScreen('Acesso indisponível',lastError,{manual:true});return}
    if(state){pill.textContent='Reconectando';const note=make('div','inline-error',lastError);main.prepend(note)}
    else errorScreen('Reconectando',lastError,{retry:true,manual:true});
    if(!e.temporary&&e.status&&e.status<500){return}
    clearTimeout(retryTimer);
    const timeout=Math.min(20000,Math.floor(1400*Math.pow(1.7,Math.min(failures,6))));
    retryTimer=setTimeout(()=>{if(!document.hidden&&!busy)load(true)},timeout);
  }
  async function load(explicit=false){
    if(busy||closed)return;
    try{const m=await api('state');failures=0;clearTimeout(retryTimer);retryTimer=null;draw(m)}
    catch(e){nextRetry(e)}
  }
  async function action(name,params={}){
    if(busy)return;busy=true;clearTimeout(retryTimer);
    main.querySelectorAll('button').forEach(b=>b.disabled=true);
    pill.textContent='Processando';
    try{
      const m=await api(name,params,22000);
      failures=0;draw(m,true);
    }catch(e){
      /* Timeout after a successful accept/choose is ambiguous. State is read-only,
         so reconcile before enabling another action. Never simulate a result. */
      try{const m=await api('state',{},14000);draw(m);pill.textContent='Sincronizado';}
      catch(ex){nextRetry(ex)}
    }finally{busy=false}
  }
  function draw(m,forceAnimation=false){
    if(!m||!m.id)return errorScreen('Resposta inválida','O servidor não devolveu dados da partida.',{retry:true});
    const wasFinished=state?.status==='finished';
    state=m;names.textContent=`${m.host} × ${m.guest}`;balance.textContent=`${m.balance} PONTOS`;
    pill.textContent=({invited:'Convite',ready:'Preparada',finished:'Finalizada',expired:'Expirada',cancelled:'Cancelada',declined:'Recusada'})[m.status]||'Arena';
    sequence++;clear();
    if(m.status==='invited'&&m.role==='host')return chooseScreen(m);
    if(m.status==='invited'){
      main.append(tag('AGUARDANDO ESCOLHA'),make('h2','big-title','Preparando duelo'),paragraph(`${m.host} está escolhendo a modalidade e os pontos.`),
        button('Atualizar',()=>load(true),'btn alt'),button('Recusar',()=>action('decline'),'btn alt'));
      return;
    }
    if(m.status==='ready')return readyScreen(m);
    if(m.status==='finished')return finishScreen(m,forceAnimation||!wasFinished);
    main.append(tag('PARTIDA ENCERRADA'),make('h2','big-title','Duelo finalizado'),paragraph('Inicie outro convite com /bet no grupo.'));
  }
  function chooseScreen(m){
    main.append(tag('SELECIONE UMA MODALIDADE'),make('h2','big-title','Um toque. Um duelo.'));
    const grid=make('div','game-grid');
    for(const g of (m.games||[])){
      if(!L.MODES[g.id])continue;
      const a=L.MODES[g.id];const b=button(a.title,()=>{selected=g.id;grid.querySelectorAll('.game').forEach(x=>x.classList.remove('active'));b.classList.add('active');description.textContent=a.desc},'game'+(selected===g.id?' active':''));b.dataset.game=g.id;grid.append(b)
    }
    const first=grid.querySelector('.game');if(!grid.querySelector(`[data-game="${selected}"]`)&&first){selected=first.dataset.game;first.classList.add('active')}
    const description=paragraph(L.MODES[selected]?.desc||'','mode-description');main.append(grid,description);
    const lab=make('label','eyelabel','PONTOS POR JOGADOR');lab.htmlFor='bet-stake';
    const input=make('input','stake-input');input.id='bet-stake';input.type='number';input.inputMode='numeric';input.min='1';input.max=String(Math.min(500,m.balance||500));input.step='1';input.value=stakeDraft;
    input.addEventListener('input',()=>stakeDraft=input.value);
    main.append(lab,input,button('Preparar duelo',()=>{
      const s=Number(input.value);if(!Number.isSafeInteger(s)||s<1||s>500||s>m.balance){input.setCustomValidity('Informe pontos disponíveis entre 1 e 500.');input.reportValidity();input.setCustomValidity('');return}
      action('choose',{game:selected,stake:s});
    }),button('Cancelar convite',()=>action('cancel'),'btn alt'));
  }
  function readyScreen(m){
    const mode=L.MODES[m.game];main.append(tag('PRONTO PARA COMEÇAR'),make('h2','big-title',mode?.title||m.game_label),paragraph(mode?.desc||'Resultado decidido pelo motor.'),
      make('div','stake-summary',`${m.stake} pontos por jogador`));
    if(m.role==='guest')main.append(button('Jogar e revelar',()=>action('accept')));
    else main.append(paragraph('Aguardando o convidado. O resultado aparecerá automaticamente aqui.'),button('Atualizar partida',()=>load(true),'btn alt'));
    main.append(button(m.role==='host'?'Cancelar':'Recusar',()=>action(m.role==='host'?'cancel':'decline'),'btn alt'));
  }
  const row=(cls,...items)=>{const r=make('div',cls);items.forEach(x=>r.append(x));return r};
  function outcomeVisual(m){
    const d=L.resultData(m);if(!d)return paragraph('Resultado concluído. Confira o vencedor acima.');
    const box=make('div','visual');box.append(tag(d.mode.title.toUpperCase()));
    const lane=row('visual-duel');
    for(let person=0;person<2;person++){
      const laneItem=make('div','lane');laneItem.append(make('div','lane-name',person===0?m.host:m.guest));
      const vals=d.rolls[person],kind=d.mode.kind;
      if(kind==='race'){
        const stats=make('div','race-total',d.sums[person]+' pontos');laneItem.append(stats);
      }else if(kind==='wheel'){
        const w=make('div','wheel');w.append(make('div','wheel-number',String(vals[0])));laneItem.append(w);
      }else if(kind==='d20'){
        const poly=make('div','d20');poly.append(make('div','d20-face',String(vals[0])));laneItem.append(poly);
      }else if(kind==='seven'){
        laneItem.append(make('div','lane-total',String(d.sums[person])));laneItem.append(paragraph(`${Math.abs(d.sums[person]-7)} de distância do 7`,'small'));
      }else{
        const tiles=row('tiles');for(const value of vals)tiles.append(make('span',`tile tile-${kind}`,L.formatItem(kind,value)));laneItem.append(tiles);
      }
      if(['dice','darts','gems'].includes(kind))laneItem.append(paragraph(`Total ${d.sums[person]}`,'small'));
      if(kind==='slots')laneItem.append(paragraph('Combinações iguais prevalecem.','small'));
      lane.append(laneItem);
    }
    box.append(lane);
    if(d.mode.kind==='race')box.append(raceGraph(d,m));
    return box;
  }
  function raceGraph(d,m){
    const wrap=make('div','graph-wrap');wrap.append(tag('CRESCIMENTO • 5 ETAPAS'));
    const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');svg.setAttribute('viewBox','0 0 300 134');svg.setAttribute('role','img');svg.setAttribute('aria-label','Evolução dos pontos de ambos os jogadores');
    const max=Math.max(1,...d.paths[0],...d.paths[1]);
    for(let i=0;i<2;i++){
      const points=[[12,122],...d.paths[i].map((v,j)=>[12+(j+1)*55,122-v/max*105])];
      const path=document.createElementNS('http://www.w3.org/2000/svg','polyline');path.setAttribute('points',points.map(([x,y])=>`${x},${y.toFixed(2)}`).join(' '));path.setAttribute('class',`race-line race-${i}`);svg.append(path);
    }
    wrap.append(svg,row('graph-legend',make('span','legend-host',m.host),make('span','legend-guest',m.guest)));
    return wrap;
  }
  function finishScreen(m,animate){
    const mine=Number(m.winner)===Number(m.viewer_id);
    const banner=make('div','result-head');banner.append(tag('RESULTADO OFICIAL'),make('h2','big-title',mine?'Vitória':'Derrota'),paragraph(`${m.host} × ${m.guest}`));main.append(banner);
    const visual=outcomeVisual(m);main.append(visual);
    main.append(row('result-detail',paragraph(`Jogo: ${L.MODES[m.game]?.title||m.game_label}`),paragraph(`Pontos: ${m.stake} | Saldo: ${m.balance}`)));
    if(m.commitment){const details=make('details','audit');const summary=make('summary','','Verificar sorteio');details.append(summary,paragraph(`Compromisso SHA-256: ${m.commitment}`,'small'));
      if(m.seed)details.append(paragraph(`Semente revelada: ${m.seed}`,'small'));main.append(details)}
    if(animate&&!window.matchMedia?.('(prefers-reduced-motion: reduce)').matches){visual.classList.add('reveal');}
  }
  function boot(){
    if(started)return;started=true;
    if(!mid)return errorScreen('Convite não identificado','A atualização anterior perdeu o identificador da partida. Abra um novo /bet pelo grupo.',{manual:true});
    if(!signed)return errorScreen('Sessão Telegram ausente','A Mini App foi aberta sem autenticação válida. Abra a mensagem privada do bot e toque em Jogar.',{manual:true});
    load();pollTimer=setInterval(()=>{if(!busy&&!document.hidden&&state&&['invited','ready'].includes(state.status))load()},5000);
    document.addEventListener('visibilitychange',()=>{if(!document.hidden&&!busy)load()});
    window.addEventListener('online',()=>{failures=0;if(!busy)load(true)});
    window.addEventListener('beforeunload',()=>{closed=true;clearTimeout(retryTimer);clearInterval(pollTimer)});
  }
  /* Telegram WebView can deliver launch parameters a frame after DOM ready. */
  (async()=>{for(let i=0;i<5&&!signed;i++){await delay(250);signed=L.signedData(T,location.search,location.hash)||signed}boot()})();
})();
