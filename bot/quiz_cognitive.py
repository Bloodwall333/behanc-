"""Progressive, reviewed reasoning quizzes and deterministic written justification scoring.

No scraping trivia providers or grading by arbitrary generated text. All answer
criteria are maintained locally; ambiguous responses are marked for retry
rather than being falsely certified. Scorekeeping uses a separate SQLite file.
"""
from __future__ import annotations
import asyncio
import html
import random
import re
import secrets
import sqlite3
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

QUIZ_COGNITIVE_VERSION = "6.6.0"

# (tier, subject, question, four options, correct index)
OBJECTIVE = [
 ('easy','Lógica','Se todo pesquisador é leitor e Ana é pesquisadora, o que podemos concluir?',('Ana é leitora','Todo leitor é pesquisador','Ana é professora','Nenhum leitor pesquisa'),0),
 ('easy','Sequências','Qual número completa 4, 9, 16, 25, ...?',('30','32','36','49'),2),
 ('easy','Proporção','Um trem percorre 150 km em 2 horas. Qual é sua velocidade média?',('60 km/h','75 km/h','100 km/h','300 km/h'),1),
 ('easy','Porcentagem','Um preço passa de R$ 120 para R$ 150. Qual foi o aumento percentual?',('20%','25%','30%','15%'),1),
 ('easy','Lógica','Se a frase “todos os carros são azuis” é falsa, o que necessariamente sabemos?',('Nenhum carro é azul','Há ao menos um carro não azul','Todos os carros são vermelhos','A maioria é azul'),1),
 ('easy','Interpretação','Qual informação melhor permite verificar uma manchete?',('Número de curtidas','Fonte primária e data','Quantidade de emojis','Opinião do primeiro comentário'),1),
 ('easy','Álgebra','Se 3x + 7 = 34, quanto vale x?',('7','8','9','11'),2),
 ('easy','Descontos','Um produto custa R$ 180 e tem desconto de 20%. Preço final?',('R$ 140','R$ 144','R$ 150','R$ 160'),1),
 ('easy','Padrões','Complete a sequência: 2, 6, 12, 20, 30, ...',('36','40','42','44'),2),
 ('easy','Raciocínio','Dois relatórios discordam sobre o mesmo evento. Melhor primeiro passo?',('Escolher o mais famoso','Verificar datas e evidências','Descartar os dois','Publicar a média'),1),
 ('medium','Probabilidade','Uma urna tem 3 bolas vermelhas e 2 azuis. Chance de tirar uma azul?',('20%','40%','50%','60%'),1),
 ('medium','Álgebra','Se 2(x − 3) = 18, qual é x?',('6','9','12','15'),2),
 ('medium','Lógica','Se P implica Q e Q é falso, qual conclusão é válida?',('P é falso','P é verdadeiro','Q é verdadeiro','Nada sobre P'),0),
 ('medium','Médias','A média de 4 notas é 7. Qual é a soma das notas?',('11','21','28','35'),2),
 ('medium','Proporção','Três máquinas fazem 18 peças por hora. Seis máquinas iguais fazem quantas?',('18','24','36','54'),2),
 ('medium','Porcentagem','R$ 200 recebe 10% de desconto e depois 10% de aumento. Preço final?',('R$ 198','R$ 200','R$ 202','R$ 180'),0),
 ('medium','Inferência','O número de testes aumentou, assim como o de casos detectados. O que falta investigar?',('Quantidade de exames','Nome do jornalista','Cor do gráfico','Dia da semana'),0),
 ('medium','História','Qual evento está diretamente ligado ao Tratado de Versalhes de 1919?',('Fim da Primeira Guerra Mundial','Início da Guerra Fria','Queda do Muro de Berlim','Revolução Industrial'),0),
 ('medium','Geometria','Retângulo de lados 8 e 5: qual a área?',('13','26','40','80'),2),
 ('medium','Comparação','Um grupo tem 5 valores: 2, 2, 3, 3, 50. Qual é a mediana?',('2','3','12','50'),1),
 ('medium','Raciocínio','Se 5 pessoas terminam uma tarefa em 12 dias, 10 pessoas igualmente produtivas levariam?',('3 dias','6 dias','12 dias','24 dias'),1),
 ('medium','Leitura crítica','Uma pesquisa relata associação, sem experimento. Qual afirmação é mais cautelosa?',('O fator necessariamente causou o efeito','Foi observada uma associação','A hipótese está provada','Não existe possível viés'),1),
 ('hard','Lógica','A afirmação “se estudo, passo” não garante qual alternativa?',('Se não passei, não estudei','Se passei, estudei','Estudar é suficiente para passar','Não passar implica não estudar'),1),
 ('hard','Probabilidade','Ao lançar dois dados honestos, qual a chance de a soma ser 7?',('1/12','1/6','1/4','1/3'),1),
 ('hard','Taxas','Um carro percorre 60 km a 30 km/h e outros 60 km a 60 km/h. Velocidade média total?',('40 km/h','45 km/h','50 km/h','60 km/h'),0),
 ('hard','Álgebra','Se x + y = 15 e x − y = 3, qual é x?',('6','8','9','12'),2),
 ('hard','Lógica','Negação de “alguns alunos passaram”:',('Todos passaram','Nenhum aluno passou','Alguns não passaram','A maioria não passou'),1),
 ('hard','Proporção','Uma receita usa 3 partes de água para 2 de concentrado. Em 20 L de mistura, água?',('8 L','10 L','12 L','15 L'),2),
 ('hard','Médias','As 3 primeiras notas têm média 6. Qual a 4ª nota para a média final ser 7?',('8','9','10','11'),2),
 ('hard','Lógica','Duas premissas: “nenhum A é B”; “todo C é A”. O que se conclui?',('Nenhum C é B','Todo B é C','Algum C é B','Todo A é C'),0),
 ('hard','Método científico','Por que usar grupo de controle num experimento?',('Eliminar toda incerteza','Comparar efeito com ausência da intervenção','Garantir resultado positivo','Substituir a amostra'),1),
 ('hard','Porcentagem','Um valor sobe 25%. Qual redução percentual o devolve ao valor inicial?',('20%','25%','30%','15%'),0),
 ('hard','Estatística','Ao comparar duas taxas em populações diferentes, o que é indispensável?',('O número bruto apenas','O tamanho de cada população','A fonte mais recente apenas','A cor dos indicadores'),1),
]

# Written questions each have two semantic requirements with Portuguese synonym stems.
# The grader is conservative: it never calls a model or pretends to judge intent.
WRITTEN = [
 ('easy','Por que duas notícias que apresentam números diferentes podem estar ambas corretas?',
  ((r'period|data|interval|mes|ano',r'fonte|criter|metod|amostr|populac'),
   'Considere o período observado e os critérios ou fontes utilizados.'),
  'Comparar período e metodologia.'),
 ('easy','Explique por que um depoimento isolado não basta para confirmar um acontecimento.',
  ((r'memor|erro|vies|percepc|falh|equivoc',r'confirm|cruz|fonte|prova|evidenc|verific'),
   'Depoimentos podem conter erros; é importante cruzar evidências independentes.'),
  'Risco de falha e verificação independente.'),
 ('easy','Por que uma conclusão deve indicar a fonte e a data de sua informação?',
  ((r'origem|autor|fonte|confiav|verific',r'data|tempo|atual|mudanc|antig|period'),
   'A fonte permite verificação e a data indica o contexto temporal.'),
  'Rastreabilidade e contexto temporal.'),
 ('easy','O que é mais confiável: uma manchete isolada ou o documento original? Justifique.',
  ((r'docum|original|primari',r'context|confirm|verific|interpret|recort'),
   'Documentos primários permitem verificar contexto e interpretação.'),
  'Fonte primária e contexto.'),
 ('medium','Por que correlação entre dois acontecimentos não demonstra necessariamente causalidade?',
  ((r'terceir|outro fator|variav|confund|coincid',r'caus|efeito|prova|direc|relac'),
   'Uma terceira variável pode explicar a relação; associação não prova causa.'),
  'Fatores de confusão e distinção entre associação e causa.'),
 ('medium','Uma pesquisa teve apenas 12 participantes. Por que não devemos generalizar o resultado?',
  ((r'pequen|12|tamanho|amostr',r'represent|populac|generaliz|vies|incertez'),
   'Uma amostra pequena pode não representar a população.'),
  'Amostra limitada e representatividade.'),
 ('medium','Por que a média salarial pode não representar a renda típica de um grupo?',
  ((r'extrem|muito alt|desigual|distorc|assimetr',r'median|distribuic|tipic|maiori'),
   'Valores extremos distorcem a média; a mediana e a distribuição ajudam.'),
  'Valores extremos e mediana.'),
 ('medium','Duas fontes discordam sobre um fato histórico. Como você investigaria?',
  ((r'document|fonte primari|registro|arquivo|evidenc',r'data|context|compar|cruz|metod'),
   'Consultar registros primários e comparar contexto, datas e versões.'),
  'Fonte primária e confronto de versões.'),
 ('hard','Por que não devemos atribuir uma causa única à morte de alguém sem documentação conclusiva?',
  ((r'prova|evidenc|investig|document|comprov',r'multipl|complex|especul|incert|hipotes|caus'),
   'Sem evidências conclusivas, atribuir um motivo específico é especulativo; as causas podem ser complexas.'),
  'Limites da evidência e risco de especulação.'),
 ('hard','Explique a diferença entre uma hipótese e uma conclusão numa investigação.',
  ((r'hipotes|possib|supos|provisori',r'evidenc|test|comprov|conclu|verific'),
   'Hipótese é explicação provisória; conclusão depende da avaliação das evidências.'),
  'Hipótese testável e conclusão sustentada.'),
 ('hard','Por que duas porcentagens não devem ser comparadas sem observar seus denominadores?',
  ((r'denomin|base|total|univers|populac',r'compar|proporc|engan|distorc|tax|amostr'),
   'Percentuais usam bases diferentes; a comparação exige conhecer os denominadores.'),
  'Base de cálculo e comparabilidade.'),
 ('hard','Por que a repetição de uma notícia em vários sites não significa confirmação independente?',
  ((r'copi|replic|mesma fonte|origem|republic',r'independ|verific|chec|evidenc|confirm'),
   'Vários sites podem copiar a mesma fonte; independência exige verificação própria.'),
  'Origem compartilhada e confirmação independente.'),
]


def norm(value):
    value=''.join(c for c in unicodedata.normalize('NFKD',str(value).lower()) if not unicodedata.combining(c))
    return re.sub(r'\s+',' ',value).strip()


def grade_written(answer, item):
    """Binary transparent rubric. Returns (passed, matched, expected_count)."""
    text=norm(answer)
    if len(text)<24 or len(text)>1300 or len(text.split())<6:
        return False, 0, 2
    groups=item[2][0]
    matched=sum(bool(re.search(r'\b(?:'+g+r')', text)) for g in groups)
    return matched == len(groups), matched, len(groups)


def difficulty_for(number):
    if number < 5:return 'easy'
    if number < 12:return 'medium'
    return 'hard'


class QuizStore:
    def __init__(self, file):
        self.file=Path(file)
        self.file.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS runs(chat_id INTEGER NOT NULL, kind TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat_id,kind));
            CREATE TABLE IF NOT EXISTS recent(chat_id INTEGER NOT NULL, kind TEXT NOT NULL, question_id INTEGER NOT NULL, at REAL NOT NULL, PRIMARY KEY(chat_id,kind,question_id));
            CREATE TABLE IF NOT EXISTS active(chat_id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL, question_id INTEGER NOT NULL, owner_id INTEGER NOT NULL, expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS written_answers(chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, user_id INTEGER NOT NULL, correct INTEGER NOT NULL, PRIMARY KEY(chat_id,message_id,user_id));
            CREATE TABLE IF NOT EXISTS scores(chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL, correct INTEGER NOT NULL DEFAULT 0, incorrect INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat_id,user_id));''')
    def connect(self):
        # MG41_RUNTIME_SHIP: commit/rollback + explicit close.
        from .sqlite_runtime_v62841 import connection
        return connection(self.file)
    def choose(self,chat_id,kind='objective',level='random'):
        bank=OBJECTIVE if kind=='objective' else WRITTEN
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            countrow=db.execute('SELECT count FROM runs WHERE chat_id=? AND kind=?',(chat_id,kind)).fetchone()
            count=countrow[0] if countrow else 0
            tier=difficulty_for(count) if level in ('random','progressive',None) else level
            available=[i for i,q in enumerate(bank) if q[0]==tier]
            seen={r[0] for r in db.execute('SELECT question_id FROM recent WHERE chat_id=? AND kind=?',(chat_id,kind)).fetchall()}
            choices=[i for i in available if i not in seen]
            if not choices:
                db.execute('DELETE FROM recent WHERE chat_id=? AND kind=?',(chat_id,kind))
                choices=available
            choice=random.choice(choices)
            db.execute('INSERT INTO recent(chat_id,kind,question_id,at) VALUES(?,?,?,?) ON CONFLICT(chat_id,kind,question_id) DO UPDATE SET at=excluded.at',(chat_id,kind,choice,time.time()))
            db.execute('INSERT INTO runs(chat_id,kind,count) VALUES(?,?,1) ON CONFLICT(chat_id,kind) DO UPDATE SET count=count+1',(chat_id,kind))
            return choice,bank[choice],tier
    def active(self,chat_id):
        with self.connect() as db:
            return db.execute('SELECT message_id,question_id,owner_id,expires FROM active WHERE chat_id=?',(chat_id,)).fetchone()
    def set_active(self,chat_id,message_id,question_id,owner_id):
        with self.connect() as db:
            db.execute('INSERT INTO active VALUES(?,?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET message_id=excluded.message_id,question_id=excluded.question_id,owner_id=excluded.owner_id,expires=excluded.expires',(chat_id,message_id,question_id,owner_id,time.time()+1200))
    def record(self,chat_id,message_id,user_id,correct):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT 1 FROM written_answers WHERE chat_id=? AND message_id=? AND user_id=?',(chat_id,message_id,user_id)).fetchone()
            if row:return False,self.score(chat_id,user_id)
            db.execute('INSERT INTO written_answers VALUES(?,?,?,?)',(chat_id,message_id,user_id,int(correct)))
            db.execute('INSERT INTO scores(chat_id,user_id,correct,incorrect) VALUES(?,?,?,?) ON CONFLICT(chat_id,user_id) DO UPDATE SET correct=correct+excluded.correct,incorrect=incorrect+excluded.incorrect',(chat_id,user_id,int(correct),int(not correct)))
            score=db.execute('SELECT correct,incorrect FROM scores WHERE chat_id=? AND user_id=?',(chat_id,user_id)).fetchone()
            return True,score
    def score(self,chat_id,user_id):
        with self.connect() as db:
            return db.execute('SELECT correct,incorrect FROM scores WHERE chat_id=? AND user_id=?',(chat_id,user_id)).fetchone() or (0,0)
    def clear(self,chat_id):
        with self.connect() as db:db.execute('DELETE FROM active WHERE chat_id=?',(chat_id,))

@dataclass
class ObjectiveQuestion:
    question:str
    options:list
    correct:int
    difficulty:str
    category:str
    key:str


def objective_question(data_dir,chat_id,difficulty='random'):
    store=QuizStore(Path(data_dir)/'quiz_cognitive.sqlite3')
    idx,q,tier=store.choose(chat_id,'objective',difficulty)
    return ObjectiveQuestion(q[2],list(q[3]),q[4],tier,q[1],f'cognitive_v1_{idx}')


class WrittenQuiz:
    def __init__(self, service):
        self.s=service
        self.store=QuizStore(service.config.data_dir/'quiz_cognitive.sqlite3')
        self.locks={}
    def lock(self,cid):
        return self.locks.setdefault(cid,asyncio.Lock())
    @staticmethod
    def keyboard():
        return InlineKeyboardMarkup([
          [InlineKeyboardButton('WRITE | Como responder',callback_data='qc:hint')],
          [InlineKeyboardButton('Próxima pergunta',callback_data='qc:next'),InlineKeyboardButton('Placar',callback_data='qc:score')],
          [InlineKeyboardButton('Encerrar',callback_data='qc:close')]])
    async def menu(self,update):
        await update.effective_message.reply_text(
            '<b>QUIZ | MODOS</b>\n\nObjetivo: /quiz ou /quiz medium\nEscrito: /quiz write',
            parse_mode='HTML',reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton('WRITE | Iniciar',callback_data='qc:start')],
                [InlineKeyboardButton('Fechar',callback_data='qc:menuclose')]]))

    def panel(self,idx,footer=''):
        q=WRITTEN[idx]
        title=f'<b>QUIZ | WRITE | {html.escape(q[0].upper())}</b>\n\n{html.escape(q[1])}'
        return title+'\n\nResponda usando <code>/write sua justificativa</code> ou respondendo a esta mensagem.\n'+('<i>'+html.escape(footer)+'</i>' if footer else '')
    async def start(self,update,context=None):
        chat=update.effective_chat
        user=update.effective_user
        if not user or chat.type not in ('group','supergroup'):raise ValueError('Inicie o quiz dentro de um grupo.')
        cfg=await self.s.db.group(chat.id)
        if not cfg or not cfg['active'] or not cfg['games_enabled']:raise ValueError('Quiz indisponível neste grupo.')
        async with self.lock(chat.id):
            row=await asyncio.to_thread(self.store.active, chat.id)
            if row and row[3]>time.time():
                if update.callback_query:
                    return await update.callback_query.answer('Já existe um quiz escrito ativo.',show_alert=True)
                return await update.effective_message.reply_text('Já existe um quiz escrito ativo. Responda à pergunta atual ou use os botões.')
            idx,_,_=await asyncio.to_thread(self.store.choose, chat.id, 'written')
            if update.callback_query:
                await update.callback_query.edit_message_text(self.panel(idx),parse_mode='HTML',reply_markup=self.keyboard())
                mid=update.callback_query.message.message_id
            else:
                sent=await update.effective_message.reply_text(self.panel(idx),parse_mode='HTML',reply_markup=self.keyboard())
                mid=sent.message_id
            await asyncio.to_thread(self.store.set_active, chat.id, mid, idx, user.id)
    async def write(self,update,context):
        chat=update.effective_chat
        if chat.type not in ('group','supergroup'):return
        words=context.args or []
        if not words:
            return await update.effective_message.reply_text('Use /write seguido de uma justificativa de ao menos 6 palavras.')
        await self.evaluate(update,' '.join(words))
    async def reply(self,update,context):
        message=update.effective_message
        if not message or not message.reply_to_message or not message.text or message.text.startswith('/'):
            return
        row=await asyncio.to_thread(self.store.active, message.chat_id)
        if row and message.reply_to_message.message_id == row[0]:
            await self.evaluate(update,message.text)
    async def evaluate(self,update,answer):
        message=update.effective_message
        user=update.effective_user
        if not user or not message:return
        cid=message.chat_id
        async with self.lock(cid):
            row=await asyncio.to_thread(self.store.active, cid)
            if not row or row[3]<time.time():
                return await message.reply_text('Não existe pergunta escrita ativa. Use /quiz write.')
            mid,idx,owner,deadline=row
            if (message.reply_to_message and message.reply_to_message.message_id!=mid):
                return
            if len(answer)>1300:return await message.reply_text('Resuma sua justificativa em até 1.300 caracteres.')
            correct,matched,total=grade_written(answer,WRITTEN[idx])
            new,score=await asyncio.to_thread(self.store.record, cid, mid, user.id, correct)
            if not new:return await message.reply_text('Sua resposta nesta rodada já foi contabilizada.')
            outcome='ACERTO' if correct else 'ERRO'
            footer=f'Última avaliação: {outcome} | Acertos: {score[0]} | Erros: {score[1]}. Critérios: {matched}/{total}.'
            try:
                await self.s.bot.edit_message_text(chat_id=cid,message_id=mid,text=self.panel(idx,footer),parse_mode='HTML',reply_markup=self.keyboard())
            except BadRequest as exc:
                if 'not modified' not in str(exc).lower():raise
    async def callback(self,update,context):
        query=update.callback_query
        if not query or not query.message:return
        cid=query.message.chat_id
        if query.data=='qc:start':
            await query.answer()
            return await self.start(update,context)
        if query.data=='qc:menuclose':
            await query.answer('Menu encerrado.')
            return await query.edit_message_reply_markup(reply_markup=None)
        if query.data=='qc:hint':
            return await query.answer('Envie /write sua justificativa, ou responda à mensagem da pergunta.',show_alert=True)
        async with self.lock(cid):
            row=await asyncio.to_thread(self.store.active, cid)
            if not row or row[0]!=query.message.message_id or row[3]<=time.time():
                return await query.answer('Rodada encerrada.',show_alert=True)
            if query.data=='qc:score':
                correct,incorrect=await asyncio.to_thread(self.store.score, cid, query.from_user.id)
                return await query.answer(f'Quiz escrito | Acertos: {correct} | Erros: {incorrect}',show_alert=True)
            if query.from_user.id!=row[2]:
                return await query.answer('Somente quem iniciou pode avançar ou encerrar.',show_alert=True)
            if query.data=='qc:close':
                await asyncio.to_thread(self.store.clear, cid)
                await query.answer('Encerrado.')
                return await query.edit_message_reply_markup(reply_markup=None)
            if query.data=='qc:next':
                idx,_,_=await asyncio.to_thread(self.store.choose, cid, 'written')
                await query.edit_message_text(self.panel(idx),parse_mode='HTML',reply_markup=self.keyboard())
                await asyncio.to_thread(self.store.set_active, cid, query.message.message_id, idx, query.from_user.id)
                return await query.answer('Próxima pergunta.')
            await query.answer()
    def install(self,app):
        app.add_handler(CommandHandler('write',self.write))
        app.add_handler(CallbackQueryHandler(self.callback,pattern=r'^qc:(start|menuclose|hint|next|score|close)$'))
        app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND & filters.REPLY,self.reply),group=1)
