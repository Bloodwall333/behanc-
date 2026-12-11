'use strict';
/* Pure display derivation. The engine is authoritative for winner and points. */
(function (root) {
  const MODES = Object.freeze({
    dice: {title:'Dado Clássico',kind:'dice',desc:'Uma face de 1 a 6 decide o duelo.'},
    d20: {title:'Dado D20',kind:'d20',desc:'Um lançamento de 1 a 20.'},
    coin: {title:'Cara ou Coroa',kind:'coin',desc:'Cara vale 0, coroa vale 1.'},
    cards: {title:'Carta Alta',kind:'cards',desc:'A carta de maior valor vence.'},
    wheel: {title:'Roleta',kind:'wheel',desc:'O número mais alto vence, de 0 a 36.'},
    doubledice: {title:'Dois Dados',kind:'dice',desc:'Vence a maior soma dos dois dados.'},
    tripledice: {title:'Três Dados',kind:'dice',desc:'Vence a maior soma dos três dados.'},
    darts: {title:'Dardos',kind:'darts',desc:'Três lançamentos, maior total vence.'},
    gems: {title:'Cristais',kind:'gems',desc:'Três cristais de 1 a 9, maior soma vence.'},
    highfive: {title:'Corrida de 5 Etapas',kind:'race',desc:'Cinco etapas com gráfico de progresso.'},
    jackpot: {title:'Caça-Níquel',kind:'slots',desc:'Três símbolos: grupos iguais prevalecem.'},
    closest7: {title:'Alvo 7',kind:'seven',desc:'Dois dados: soma mais próxima de 7.'}
  });
  function queryId(search, unsafe, hash) {
    const q=new URLSearchParams(search||'');
    const h=new URLSearchParams((hash||'').replace(/^#/,''));
    const candidates=[q.get('match'),unsafe?.start_param,q.get('tgWebAppStartParam'),h.get('tgWebAppStartParam')];
    return candidates.find(x=>typeof x==='string'&&/^[a-f0-9]{24}$/.test(x))||'';
  }
  function signedData(webapp,search,hash) {
    const q=new URLSearchParams(search||'');const h=new URLSearchParams((hash||'').replace(/^#/,''));
    return webapp?.initData||h.get('tgWebAppData')||q.get('tgWebAppData')||'';
  }
  function cleanNumber(x) { return Number.isSafeInteger(x)?x:0; }
  function resultData(m) {
    const mode=MODES[m?.game];
    const rolls=m?.outcome?.rolls;
    if(!mode||!Array.isArray(rolls)||rolls.length!==2||!rolls.every(p=>Array.isArray(p)&&p.every(Number.isSafeInteger)))return null;
    const sums=rolls.map(p=>p.reduce((a,b)=>a+b,0));
    const paths=rolls.map(p=>p.reduce((a,x)=>{a.push(x+(a.length?a[a.length-1]:0));return a},[]));
    return {mode,rolls,sums,paths, winner:m.winner, host:m.host,guest:m.guest};
  }
  function formatItem(kind,n) {
    if(kind==='coin')return n===0?'CARA':'COROA';
    if(kind==='slots')return ['◇','●','◆','■','✧','✦'][Math.max(0,Math.min(5,n-1))];
    if(kind==='cards')return ({11:'J',12:'Q',13:'K'})[n]||String(n);
    return String(n);
  }
  const api={MODES,queryId,signedData,resultData,formatItem,cleanNumber};
  if(typeof module!=='undefined'&&module.exports)module.exports=api;
  root.BehancGameLogic=api;
})(typeof window!=='undefined'?window:globalThis);
