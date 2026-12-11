"""Curated, subject-diverse BEHANC quiz set; three graded items per subject.

Each entry is (difficulty, stem, (A,B,C,D), index of the single correct answer).
Avoids fabricated legal citations or claims about mutable regulations.
Existing bank, per-chat answer scores and historical question keys are unchanged.
"""
from __future__ import annotations

SUBJECTS = {
'Direito Constitucional': [
 ('easy','Qual documento é a lei fundamental do Estado brasileiro?',('Código Civil','Constituição Federal','Código Penal','Regimento do Senado'),1),
 ('medium','Segundo a Constituição de 1988, quais são os Poderes da União, independentes e harmônicos?',('Executivo, Legislativo e Judiciário','Federal, Estadual e Municipal','Polícia, Ministério Público e Exército','Presidência, Senado e TCU'),0),
 ('hard','Qual órgão exerce, precipuamente, a guarda da Constituição Federal?',('Superior Tribunal de Justiça','Tribunal Superior Eleitoral','Supremo Tribunal Federal','Congresso Nacional'),2)],
'Psicologia Geral': [
 ('easy','Qual campo estuda cientificamente o comportamento e processos mentais?',('Psicologia','Geologia','Astronomia','Contabilidade'),0),
 ('medium','O que caracteriza um reforço positivo na análise do comportamento?',('Remover um estímulo desagradável','Apresentar consequência que aumenta uma resposta','Aplicar punição após toda resposta','Eliminar qualquer aprendizagem'),1),
 ('hard','Qual distinção entre correlação e causalidade é metodologicamente correta?',('Correlação prova causa','Correlação exclui influência comum','Correlação não demonstra, isoladamente, causalidade','Causalidade depende apenas de amostra grande'),2)],
'Psicologia Social': [
 ('easy','Qual tema é investigado pela psicologia social?',('Interação entre indivíduos e grupos','Órbitas planetárias','Reações nucleares','Processos de soldagem'),0),
 ('medium','O que é conformidade social?',('Mudança de resposta sob influência do grupo','Ausência de interação social','Diagnóstico individual automático','Memória episódica'),0),
 ('hard','Qual prática reduz viés de confirmação em uma pesquisa de atitudes?',('Selecionar apenas evidências favoráveis','Testar hipóteses alternativas','Excluir respostas discordantes','Divulgar só resultados significativos'),1)],
'Psicologia Cognitiva': [
 ('easy','Qual processo está associado à codificação e recuperação de informações?',('Memória','Digestão','Evaporação','Osmose'),0),
 ('medium','Qual função é especialmente exigida ao ignorar distrações durante uma tarefa?',('Atenção seletiva','Reflexo patelar','Homeostase térmica','Transdução auditiva periférica'),0),
 ('hard','Qual tarefa avalia atualização de informações na memória de trabalho?',('Repetir sequência em ordem inversa','Medir estatura','Identificar grupo sanguíneo','Medir frequência cardíaca em repouso'),0)],
'Psicologia do Desenvolvimento': [
 ('easy','O desenvolvimento humano inclui mudanças em qual dimensão?',('Somente altura','Aspectos cognitivos, sociais e físicos','Apenas renda','Somente vocabulário'),1),
 ('medium','Qual conceito descreve a compreensão de que outras pessoas podem ter crenças distintas?',('Teoria da mente','Reforço intermitente','Equilíbrio químico','Condicionamento clássico'),0),
 ('hard','Por que um estudo longitudinal é útil no desenvolvimento?',('Compara pessoas apenas em um instante','Acompanha mudanças nos mesmos participantes ao longo do tempo','Elimina todas as variáveis de confusão','Substitui consentimento ético'),1)],
'Neurociência': [
 ('easy','Qual célula é especializada em transmitir sinais no sistema nervoso?',('Neurônio','Hemácia','Osteócito','Queratinócito'),0),
 ('medium','O que é uma sinapse?',('Ponto de comunicação entre neurônios ou células-alvo','Camada externa do osso','Divisão do coração','Região do fígado'),0),
 ('hard','Qual afirmação sobre plasticidade neural é correta?',('O cérebro nunca muda após a infância','Experiência pode alterar a organização de circuitos neurais','A aprendizagem independe do cérebro','Todo neurônio se divide diariamente'),1)],
'Sociologia': [
 ('easy','O estudo das relações e estruturas sociais pertence principalmente à:',('Sociologia','Mineralogia','Óptica','Botânica'),0),
 ('medium','O que significa socialização na sociologia?',('Aprender normas e práticas sociais','Ficar permanentemente isolado','Aumentar impostos','Substituir eleições'),0),
 ('hard','Por que a mobilidade social deve ser analisada com dados de origem e destino?',('Para eliminar diferenças entre classes','Para verificar mudanças na posição social','Para descrever apenas gostos pessoais','Para provar meritocracia por definição'),1)],
'Antropologia': [
 ('easy','Qual conceito envolve práticas, valores e símbolos compartilhados?',('Cultura','Altitude','Massa molar','Voltagem'),0),
 ('medium','O que é etnocentrismo?',('Julgar outra cultura pelos padrões da própria','Aprender uma língua estrangeira','Pesquisar com consentimento','Descrever costumes sem julgá-los'),0),
 ('hard','Qual princípio é fundamental na observação participante ética?',('Ocultar riscos relevantes dos participantes','Respeitar consentimento e contexto sociocultural','Eliminar notas de campo','Presumir que toda cultura é homogênea'),1)],
'Ciência Política': [
 ('easy','Em uma democracia representativa, cidadãos elegem:',('Representantes políticos','Os pontos cardeais','Leis da física','Fusos horários'),0),
 ('medium','Qual função do sistema de freios e contrapesos?',('Concentrar todo poder em uma pessoa','Limitar e fiscalizar o exercício do poder','Eliminar o Judiciário','Impedir toda decisão governamental'),1),
 ('hard','Qual risco institucional surge quando o Executivo controla a fiscalização de seus atos?',('Aumento automático de transparência','Enfraquecimento da prestação de contas','Eliminação de conflitos de interesse','Ampliação garantida da independência judicial'),1)],
'Direito Administrativo': [
 ('easy','A administração pública brasileira está sujeita ao princípio da:',('Legalidade','Arbitrariedade','Hereditariedade','Improvisação obrigatória'),0),
 ('medium','Qual princípio exige divulgação dos atos administrativos, ressalvadas exceções legais?',('Publicidade','Pessoalidade','Sigilo absoluto','Exclusividade'),0),
 ('hard','Qual alternativa distingue ato vinculado de discricionário?',('Ambos permitem escolhas ilimitadas','No vinculado a lei determina requisitos e conteúdo essencial','Discricionário dispensa controle judicial','Vinculado não exige motivação em qualquer hipótese'),1)],
'Direito Civil': [
 ('easy','Um contrato é, em regra, uma espécie de:',('Acordo de vontades com efeitos jurídicos','Sentença penal','Votação legislativa','Documento sem conteúdo jurídico'),0),
 ('medium','No direito privado, a boa-fé objetiva está relacionada a:',('Lealdade e conduta cooperativa nas relações','Sigilo de todo contrato','Ausência de obrigações','Liberdade irrestrita de prejudicar terceiros'),0),
 ('hard','O que diferencia capacidade de direito e capacidade de exercício?',('São sempre idênticas','A primeira é titularidade de direitos; a segunda é exercício pessoal','Ambas dependem exclusivamente da renda','A segunda existe apenas para pessoas jurídicas'),1)],
'Direitos Humanos': [
 ('easy','Qual princípio afirma que direitos humanos pertencem a todas as pessoas?',('Universalidade','Exclusividade','Territorialidade estrita','Revogação automática'),0),
 ('medium','A proibição da tortura está associada à proteção da:',('Dignidade humana','Produtividade empresarial','Concorrência mercantil','Política monetária'),0),
 ('hard','Qual distinção é adequada entre igualdade formal e material?',('Formal busca mesmas normas; material considera desigualdades concretas','Material dispensa direitos','Formal exige resultados idênticos sempre','Ambas proíbem políticas públicas'),0)],
'Língua Portuguesa': [
 ('easy','Na frase “O aluno estudou”, qual palavra é o verbo?',('aluno','O','estudou','frase'),2),
 ('medium','Qual é a função de “porque” em “Fiquei em casa porque chovia”?',('Indicar causa','Indicar oposição','Indicar condição hipotética','Indicar finalidade'),0),
 ('hard','Em “Embora estivesse cansada, continuou”, qual relação é expressa?',('Concessão','Causa','Consequência necessária','Comparação'),0)],
'Literatura Brasileira': [
 ('easy','Quem escreveu o romance Dom Casmurro?',('Machado de Assis','Clarice Lispector','Graciliano Ramos','José de Alencar'),0),
 ('medium','Qual movimento é associado à Semana de Arte Moderna de 1922?',('Modernismo','Arcadismo','Barroco colonial','Trovadorismo'),0),
 ('hard','Qual característica é marcante na prosa de Machado de Assis?',('Ironia e análise psicológica','Ausência de narrador','Uso exclusivo de versos','Narrativas sem ambiguidade'),0)],
'Redação e Retórica': [
 ('easy','Qual elemento apresenta a ideia central defendida em um texto argumentativo?',('Tese','Legenda','Rodapé','Epígrafe obrigatória'),0),
 ('medium','Uma conclusão eficaz em texto dissertativo deve:',('Relacionar-se coerentemente à argumentação','Introduzir tema totalmente diferente','Negar toda evidência apresentada','Repetir frases sem finalidade'),0),
 ('hard','O que caracteriza uma falácia ad hominem?',('Refutar uma tese apenas atacando a pessoa que a defende','Examinar evidências','Apresentar contraexemplo pertinente','Estabelecer premissas explícitas'),0)],
'Química': [
 ('easy','Qual elemento químico possui símbolo O?',('Oxigênio','Ouro','Ósmio','Hidrogênio'),0),
 ('medium','Qual grandeza mede o número de prótons no núcleo?',('Número atômico','Número de massa menos elétrons','Densidade','Calor específico'),0),
 ('hard','Em uma reação química balanceada, o que é conservado?',('Número de átomos de cada elemento','Número de moléculas em todo caso','Volume dos gases sempre','Temperatura necessariamente'),0)],
'Ecologia': [
 ('easy','Como se chama o conjunto de organismos da mesma espécie numa área?',('População','Bioma','Atmosfera','Mineral'),0),
 ('medium','Qual papel típico dos decompositores em ecossistemas?',('Reciclar nutrientes da matéria orgânica','Produzir toda luz solar','Eliminar ciclos biogeoquímicos','Impedir fluxo de energia'),0),
 ('hard','Qual tendência costuma ocorrer após perda de um predador de topo?',('Possível efeito em cascata sobre outras populações','Aumento obrigatório de toda biodiversidade','Extinção instantânea do bioma','Ausência garantida de impactos'),0)],
'Astronomia': [
 ('easy','Qual estrela está no centro do Sistema Solar?',('Sol','Sirius','Polaris','Betelgeuse'),0),
 ('medium','A sucessão de dias e noites decorre principalmente da:',('Rotação da Terra','Translação de Marte','Inclinação da Lua','Distância até Júpiter'),0),
 ('hard','Por que ocorrem as estações do ano?',('Inclinação do eixo da Terra associada à translação','Mudança extrema da massa terrestre','Rotação reversa anual','Alinhamento constante da Lua'),0)],
'Geopolítica': [
 ('easy','Geopolítica estuda relações entre poder e:',('Espaço geográfico','Reações orgânicas','Células sanguíneas','Classes gramaticais'),0),
 ('medium','Qual exemplo demonstra interdependência econômica internacional?',('Cadeias produtivas em vários países','Isolamento comercial total','Ausência de importações em todo lugar','Fim das moedas'),0),
 ('hard','Qual consequência plausível de um bloqueio em importante rota marítima?',('Aumento de custos e atrasos no comércio','Eliminação global do transporte','Queda obrigatória de todos os preços','Independência automática dos importadores'),0)],
'Relações Internacionais': [
 ('easy','Qual organização tem entre suas finalidades manter a paz internacional?',('ONU','FIFA','OCDE exclusivamente esportiva','OPEP como corte penal'),0),
 ('medium','O que é diplomacia?',('Condução de relações entre Estados e outros atores internacionais','Controle de reações químicas','Produção agrícola apenas','Classificação de solos'),0),
 ('hard','O que descreve um dilema de segurança entre Estados?',('Medidas defensivas de um podem parecer ameaças a outro','Todos compartilham interesses idênticos','Armas sempre eliminam desconfiança','Acordos nunca alteram percepções'),0)],
'Educação Financeira': [
 ('easy','Qual é uma finalidade básica da reserva de emergência?',('Cobrir imprevistos financeiros','Garantir lucro especulativo','Substituir toda renda','Evitar qualquer orçamento'),0),
 ('medium','O que significa diversificar investimentos?',('Distribuir recursos entre ativos distintos','Concentrar tudo em um único ativo','Eliminar todos os riscos','Operar sempre com alavancagem'),0),
 ('hard','Por que é importante considerar a inflação ao avaliar rendimento?',('Ela afeta o poder de compra do retorno','Ela aumenta sempre o retorno real','Ela elimina o risco de crédito','Ela torna juros irrelevantes'),0)],
'Administração': [
 ('easy','Planejamento organizacional envolve principalmente:',('Definir objetivos e ações','Ignorar recursos','Eliminar metas','Evitar responsabilidades'),0),
 ('medium','Qual indicador permite comparar resultado obtido com objetivo previsto?',('Indicador de desempenho','Número de paredes','Cor do uniforme','Apenas tempo de almoço'),0),
 ('hard','Qual benefício da segregação de funções em processos críticos?',('Reduzir oportunidade de fraude e erro não detectado','Concentrar autorização e auditoria na mesma pessoa','Eliminar rastreabilidade','Dispensar prestação de contas'),0)],
'Empreendedorismo': [
 ('easy','O que é uma proposta de valor?',('Benefício oferecido ao cliente','Somente nome da empresa','A cor de um logotipo','Número de concorrentes'),0),
 ('medium','Qual prática ajuda a validar uma ideia de negócio?',('Testar hipóteses com clientes reais','Ignorar feedback','Investir tudo sem pesquisa','Copiar preços sem analisar custos'),0),
 ('hard','O que caracteriza o risco de concentração de receita?',('Dependência excessiva de poucos clientes','Diversificação ampla de receitas','Ausência de custos fixos','Ter muitos canais de aquisição'),0)],
'Saúde Coletiva': [
 ('easy','Vacinação é uma medida de:',('Prevenção de doenças','Diagnóstico por imagem','Cirurgia vascular','Tratamento exclusivamente estético'),0),
 ('medium','Qual é a função da vigilância epidemiológica?',('Monitorar eventos de saúde e orientar ações','Substituir todos os hospitais','Eliminar registro de casos','Restringir dados clínicos a boatos'),0),
 ('hard','O que é um fator de confusão em estudo observacional?',('Variável associada à exposição e ao desfecho que pode distorcer a relação','Prova automática de causalidade','Erro inevitável de digitação','Condição que dispensa ajustes'),0)],
'Bioética': [
 ('easy','O consentimento informado respeita principalmente qual princípio?',('Autonomia','Aleatoriedade','Lucratividade','Obediência irrestrita'),0),
 ('medium','A beneficência em saúde orienta o profissional a:',('Promover o bem-estar do paciente','Ignorar riscos','Ocultar objetivos da pesquisa','Priorizar interesses externos sempre'),0),
 ('hard','Em pesquisas com pessoas, por que a revisão ética independente é importante?',('Avaliar riscos, benefícios e proteção dos participantes','Garantir resultado positivo','Eliminar necessidade de consentimento','Substituir o método científico'),0)],
'Pedagogia': [
 ('easy','Qual é uma finalidade da avaliação formativa?',('Acompanhar e orientar a aprendizagem','Apenas punir erros','Impedir feedback','Excluir planejamento didático'),0),
 ('medium','O que caracteriza aprendizagem ativa?',('Participação do estudante na construção do conhecimento','Recepção passiva obrigatória','Ausência de objetivos','Eliminação de qualquer orientação docente'),0),
 ('hard','Qual adaptação favorece acessibilidade pedagógica?',('Oferecer diferentes meios de acesso e expressão','Adotar uma única via para todos','Ignorar barreiras sensoriais','Restringir materiais alternativos'),0)],
'Comunicação': [
 ('easy','Qual elemento recebe e interpreta uma mensagem?',('Receptor','Frequência cardíaca','Substrato','Coeficiente'),0),
 ('medium','O que são ruídos na comunicação?',('Fatores que interferem na transmissão ou compreensão','Somente volume alto','Sempre um erro do receptor','Apenas problemas tecnológicos'),0),
 ('hard','Qual estratégia reduz ambiguidade numa instrução operacional?',('Definir termos e critérios verificáveis','Usar siglas sem explicação','Misturar objetivos contraditórios','Omitir responsáveis e prazos'),0)],
'Artes Visuais': [
 ('easy','Qual elemento visual descreve áreas claras e escuras?',('Valor tonal','Sintaxe','Latitude','Molaridade'),0),
 ('medium','O contraste em uma composição pode ajudar a:',('Estabelecer hierarquia e foco visual','Eliminar toda percepção de forma','Impedir leitura','Tornar elementos necessariamente idênticos'),0),
 ('hard','Qual princípio descreve repetição organizada de elementos visuais?',('Ritmo','Oxidação','Declinação','Semântica'),0)],
'Musicologia': [
 ('easy','O ritmo musical organiza principalmente:',('Durações e acentos no tempo','Elementos químicos','Latitude','Códigos jurídicos'),0),
 ('medium','Qual diferença fundamental entre melodia e harmonia?',('Melodia organiza notas sucessivas; harmonia combina notas simultâneas','Ambas significam exclusivamente volume','Melodia é sempre percussiva','Harmonia exclui intervalos'),0),
 ('hard','O que expressa uma modulação tonal?',('Mudança de centro tonal ao longo da música','Alteração obrigatória de instrumento','Silêncio total','Aumento fixo de andamento'),0)],
'Ciência Ambiental': [
 ('easy','Qual processo transforma vapor de água em gotículas?',('Condensação','Fusão nuclear','Sublimação inversa de metais','Combustão'),0),
 ('medium','Qual ação reduz erosão hídrica do solo?',('Manter cobertura vegetal adequada','Retirar toda vegetação das encostas','Aumentar escoamento superficial','Compactar todas as nascentes'),0),
 ('hard','Qual é uma limitação de estimar qualidade ambiental por indicador único?',('Pode ignorar dimensões e impactos não capturados','Garante descrição completa do ecossistema','Elimina incerteza','Dispensa séries temporais'),0)],
'Engenharia de Software': [
 ('easy','Qual é o propósito principal de um teste automatizado?',('Verificar comportamento esperado do software','Aumentar erros propositalmente','Substituir todo projeto','Ocultar falhas'),0),
 ('medium','O que é regressão de software?',('Falha introduzida em comportamento que antes funcionava','Exclusivamente novo recurso','Mudança apenas de cores','Aumento garantido de desempenho'),0),
 ('hard','Qual vantagem da idempotência em uma operação repetível?',('Repeti-la não produz efeitos adicionais indevidos','Ela garante execução sem rede','Ela dispensa autenticação','Ela elimina todas as falhas lógicas'),0)],
'Psicologia Experimental': [
 ('easy','Em um experimento, a variável dependente é aquela:',('Cujo resultado é observado ou medido','Que nunca é registrada','Sempre igual à idade','Que substitui a hipótese'),0),
 ('medium','A randomização de participantes ajuda a:',('Reduzir desequilíbrios sistemáticos entre grupos','Provar qualquer hipótese','Impedir medidas objetivas','Excluir a necessidade de amostra'),0),
 ('hard','Qual vantagem do pré-registro de hipóteses e análises?',('Distinguir testes previstos de análises exploratórias','Garantir significância estatística','Eliminar vieses em todos os estudos','Substituir replicação'),0)],
'História do Brasil': [
 ('easy','Em que ano foi proclamada a República no Brasil?',('1889','1822','1500','1988'),0),
 ('medium','Qual marco histórico ocorreu em 1822?',('Independência política do Brasil','Abolição da escravatura','Promulgação da Constituição de 1988','Proclamação da República'),0),
 ('hard','Qual consequência institucional veio com a Constituição de 1988?',('Consolidação de direitos fundamentais na redemocratização','Extinção do Congresso Nacional','Retorno da monarquia','Fim do sistema federativo'),0)],
'Filosofia da Ciência': [
 ('easy','Uma hipótese científica deve permitir, em princípio:',('Confronto com evidências','Aceitação sem exame','Imunidade permanente à crítica','Ausência de definições'),0),
 ('medium','O que significa replicação de um estudo?',('Realizar nova investigação para avaliar consistência dos achados','Publicar apenas o resumo','Excluir resultados negativos','Repetir a conclusão sem método'),0),
 ('hard','Por que falsificabilidade não equivale a provar uma teoria falsa?',('Trata-se da possibilidade lógica de teste que poderia refutá-la','Exige confirmação universal','É sinônimo de plágio','Garante verdade permanente'),0)],
'Metodologia da Pesquisa': [
 ('easy','Qual seção de um estudo descreve como a investigação foi conduzida?',('Métodos','Agradecimentos','Epígrafe','Índice remissivo'),0),
 ('medium','Por que amostras não representativas podem induzir erro?',('Podem distorcer estimativas da população de interesse','Aumentam precisão automaticamente','Dispensam critérios de inclusão','Garantem causalidade'),0),
 ('hard','O que diferencia revisão sistemática de revisão narrativa informal?',('Métodos explícitos e reproduzíveis de busca e seleção','Proibição de avaliar qualidade','Dependência de uma única opinião','Ausência de critérios'),0)],
'Arquitetura de Computadores': [
 ('easy','Qual componente executa instruções de programas?',('Processador','Teclado','Monitor','Fonte de texto'),0),
 ('medium','A memória RAM é utilizada principalmente para:',('Armazenamento temporário de dados em uso','Armazenamento óptico permanente','Captura física de imagens','Alimentação elétrica'),0),
 ('hard','Qual diferença típica entre cache e armazenamento secundário?',('Cache tem baixa latência e capacidade menor','Cache sempre é mais lento que disco','Armazenamento secundário é volátil por definição','Ambos são logicamente idênticos'),0)],
'Segurança da Informação': [
 ('easy','Qual é a finalidade principal da autenticação?',('Verificar a identidade declarada','Comprimir arquivos','Converter moedas','Reduzir brilho da tela'),0),
 ('medium','O princípio do menor privilégio recomenda:',('Dar apenas as permissões necessárias','Conceder acesso administrativo universal','Compartilhar senhas por padrão','Eliminar registro de auditoria'),0),
 ('hard','Qual medida ajuda contra repetição indevida de uma transação?',('Identificador idempotente associado ao pedido','Reenviar sem limites','Usar somente nomes visíveis','Desabilitar logs de auditoria'),0)],
}


def curated_subject_bank(make_question):
    """Transform reviewed subject entries into the engine's validated Question objects."""
    questions = []
    for subject, triples in SUBJECTS.items():
        for tier, stem, choices, answer in triples:
            questions.append(make_question(tier, subject, stem, choices, answer))
    return questions
