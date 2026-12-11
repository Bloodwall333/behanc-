"""Deterministic parametric school-question generator, without outside AI/network.

Every (difficulty, sequence) represents one independently reproducible problem.
The sequence is a durable database counter and never rewinds when a quiz is sent.
No claims of factual originality from a remote source are made.
"""
from __future__ import annotations

import math
import random
from fractions import Fraction


def _choices(answer, wrong, seq: int):
    values = list(dict.fromkeys([str(answer), *(str(v) for v in wrong)]))
    if len(values) != 4:
        raise ValueError('generated choices must be distinct')
    rng = random.Random((seq * 2166136261) ^ 0x5F3579C1)
    rng.shuffle(values)
    return tuple(values), values.index(str(answer))


def create(tier: str, sequence: int) -> dict:
    """Produce logically checkable variations for easy, medium and hard.

    The sequence affects quantities directly or appears as an explicit case ID;
    prompts never repeat as the sequence increases, even after a restart.
    """
    if tier not in ('easy', 'medium', 'hard') or sequence < 0:
        raise ValueError('invalid level or sequence')
    n = sequence + 37
    kind = sequence % 10
    case = f'Estudo {sequence + 1}'
    visual = None

    if tier == 'easy':
        if kind == 0:
            a, b = n + 8, n * 2 + 11
            result = a + b
            subject = 'Aritmética'
            question = f'{case}: um estoque recebeu {a} cadernos e depois mais {b}. Qual é o total de cadernos?'
            wrong = (result + a, result - a, result + 10)
        elif kind == 1:
            price = 120 + 20*n
            discount = (n % 4 + 1) * 10
            result = price * (100 - discount) // 100
            subject = 'Porcentagens'
            question = f'{case}: um livro custa R$ {price} e teve desconto de {discount}%. Qual é o preço final em reais?'
            wrong = (price, result + discount, result - 10)
        elif kind == 2:
            base = n + 6
            multiplier = 3 + n % 4
            result = base * multiplier
            subject = 'Proporcionalidade'
            question = f'{case}: cada caixa contém {base} lápis. Quantos lápis há em {multiplier} caixas iguais?'
            wrong = (result + base, result - base, base + multiplier)
        elif kind == 3:
            start,step = n+1, 2+n%5
            result = start + 4*step
            subject = 'Sequências numéricas'
            question = f'{case}: considere {start}, {start+step}, {start+2*step}, {start+3*step}, ... Qual é o próximo termo?'
            wrong = (result-step, result+step, result+1)
        elif kind == 4:
            a,b = n+6,n%14+7
            result = 2*(a+b)
            subject = 'Geometria'
            question = f'{case}: um retângulo possui lados de {a} cm e {b} cm. Qual é o seu perímetro em cm?'
            wrong = (a*b, a+b, 2*a+b)
        elif kind == 5:
            a,b,c = n+3,n+9,n+15
            result = (a+b+c)//3
            subject = 'Média aritmética'
            question = f'{case}: as pontuações foram {a}, {b} e {c}. Qual é a média aritmética?'
            wrong = (result+3, result-3, a+b+c)
        elif kind == 6:
            a,b = n+20,n%18+3
            result = a-b
            subject = 'Subtração'
            question = f'{case}: uma equipe tinha {a} itens e utilizou {b}. Quantos sobraram?'
            wrong = (a+b, result+1, result+2)
        elif kind == 7:
            hours = n + 2
            result = hours*60
            subject = 'Unidades de medida'
            question = f'{case}: {hours} horas correspondem a quantos minutos?'
            wrong = (hours*30, result+60, hours+60)
        elif kind == 8:
            a,b = 5+n, 6+n
            result = a*b
            subject = 'Área de figuras planas'
            question = f'{case}: um piso retangular tem {a} m por {b} m. Qual é a área em metros quadrados?'
            wrong = (a+b, 2*(a+b), result+a)
        else:
            a = n+11
            b = n%7 + 2
            result = a*b
            subject = 'Multiplicação'
            question = f'{case}: {a} pacotes possuem {b} unidades cada. Quantas unidades existem no total?'
            wrong = (result+a, result-b, a+b)
    elif tier == 'medium':
        if kind == 0:
            a, x, b = n%7+3, n+4, n%19+5
            total = a*x+b
            result = x
            subject = 'Equações do 1º grau'
            question = f'{case}: resolva {a}x + {b} = {total}. Qual é o valor de x?'
            wrong = (x+1, x-1, x+2)
        elif kind == 1:
            a,b = n+3, 3+n%11
            numerator=a
            denominator=a+b
            fraction=Fraction(numerator,denominator)
            result = f'{fraction.numerator}/{fraction.denominator}'
            subject = 'Probabilidade'
            question = f'{case}: há {a} bolas azuis e {b} vermelhas na urna. Qual é a probabilidade de sair azul?'
            wrong = (f'{denominator}/{numerator}', f'{b}/{denominator}', '1/1')
        elif kind == 2:
            start,delta = n+6, 3+n%10
            result = start+6*delta
            subject = 'Progressões aritméticas'
            question = f'{case}: uma P.A. tem primeiro termo {start} e razão {delta}. Qual é o sétimo termo?'
            wrong = (start+5*delta, start+7*delta, result+1)
        elif kind == 3:
            a = n+8
            b = n%9+4
            result = a*b
            subject = 'Proporção e escala'
            question = f'{case}: no mapa, cada 1 cm equivale a {a} km. Quantos km correspondem a {b} cm?'
            wrong = (a+b, result+b, result-a)
        elif kind == 4:
            n1,n2=7+n%17, 12+n%11
            m1,m2=n+9,n+21
            weighted=Fraction(n1*m1+n2*m2,n1+n2)
            result=f'{float(weighted):.2f}'
            subject = 'Estatística'
            question = f'{case}: qual a média global ponderada das duas turmas exibidas na tabela (duas casas decimais)?'
            wrong = (f'{float(weighted)+0.50:.2f}',f'{float(weighted)+1:.2f}',f'{float(weighted)-1:.2f}')
            visual={'kind':'table','title':'BOLETIM DE DUAS TURMAS',
                'subtitle':'Médias de desempenho e quantidade de estudantes',
                'columns':['Turma','Pessoas','Média'],
                'rows':[['A',str(n1),str(m1)],['B',str(n2),str(m2)]],
                'note':'Pondere as médias pelo total de estudantes.'}
        elif kind == 5:
            side=n+3
            result=side*side
            subject='Geometria'
            question=f'{case}: qual a área de um quadrado de lado {side} cm, em cm²?'
            wrong=(4*side,2*side,result+side)
        elif kind == 6:
            p=n+10
            x=p*2
            result=x//2
            subject='Razão e fração'
            question=f'{case}: uma solução de {x} mL usa metade do volume de reagente A. Quantos mL são de A?'
            wrong=(x,x//4,x//2+2)
        elif kind == 7:
            a,b,c=2*n+1,3*n+5,4*n+9
            result=b-a
            subject='Interpretação de gráficos'
            question=f'{case}: considere o gráfico: qual o acréscimo do grupo B em relação ao grupo A?'
            wrong=(result+2,c-a,result-2)
            visual={'kind':'bar','title':'LEVANTAMENTO DE DADOS','subtitle':'Número de ocorrências por categoria',
                    'bars':[('A',a),('B',b),('C',c)],'note':'Compare apenas as barras A e B.'}
        elif kind == 8:
            a=n+4
            b=5+n%9
            result=a+b
            subject='Equações lineares'
            question=f'{case}: um número x somado a {b} equivale a {result}. Qual é x?'
            wrong=(result,b,a+2)
            result=a
        else:
            a=n+5
            pct=10
            result=a*10
            subject='Porcentagens'
            question=f'{case}: em uma pesquisa, {a} pessoas representam 10% da amostra. Qual é o total pesquisado?'
            wrong=(a*5,a*20,a+10)
    else:  # hard
        if kind == 0:
            control_pre,control_post=n+10,n+14
            treat_pre,treat_post=n+20,n+35+n%8
            result=(treat_post-treat_pre)-(control_post-control_pre)
            subject='Método científico'
            question=f'{case}: qual é o efeito pela diferença-em-diferenças entre os grupos da tabela?'
            wrong=(result+2,result-2,result+7)
            visual={'kind':'table','title':'ANÁLISE DE INTERVENÇÃO',
                'subtitle':'Comparação da evolução entre dois grupos',
                'columns':['Grupo','Antes','Depois'],
                'rows':[['Controle',str(control_pre),str(control_post)],['Intervenção',str(treat_pre),str(treat_post)]],
                'note':'Efeito = (depois − antes) da intervenção menos o mesmo cálculo no controle.'}
        elif kind == 1:
            a,b=n+10,n%20+7
            result=Fraction(a*(a-1),(a+b)*(a+b-1))
            subject='Probabilidade combinatória'
            question=f'{case}: urna com {a} bolas azuis e {b} vermelhas; duas saídas sem reposição. Qual a chance de ambas serem azuis?'
            correct=f'{result.numerator}/{result.denominator}'
            wrong=(f'{a}/{a+b}',f'{b}/{a+b}',f'{(a-1)}/{(a+b)}')
            result=correct
        elif kind == 2:
            a,b=n+14,n+7
            res=a*a-b*b
            result=res
            subject='Produtos notáveis'
            question=f'{case}: calcule {a}² − {b}² usando produtos notáveis.'
            wrong=(res+a,res-b,(a-b)**2)
        elif kind == 3:
            a=n+12
            step=n%7+2
            terms=6
            result=(2*a+(terms-1)*step)*terms//2
            subject='Somas de progressões'
            question=f'{case}: qual a soma dos seis primeiros termos da P.A. com a₁={a} e razão={step}?'
            wrong=(a*terms,result+step,result-step)
        elif kind == 4:
            a=n%12+2
            b=n+11
            result=a*b
            subject='Cálculo de sistemas'
            question=f'{case}: se x+y={a+b} e x−y={b-a}, quanto vale x·y?'
            wrong=(a+b,b*b,result+a)
        elif kind == 5:
            a=n+32
            result=2*a
            subject='Análise de divisibilidade'
            question=f'{case}: entre 1 e {6*a}, quantos números inteiros são divisíveis por 2 ou por 3?'
            wrong=(a,3*a,5*a)
            result=4*a
        elif kind == 6:
            a=n+10
            result=a*(a+1)//2
            subject='Combinatória'
            question=f'{case}: uma rede tem {a+1} vértices. Se cada par é ligado uma única vez, quantas arestas existem?'
            wrong=(result-a,result+a,a*a)
        elif kind == 7:
            a=n+9
            delta=n%9+2
            result=2*(a+delta)+3
            subject='Raciocínio algébrico'
            question=f'{case}: resolva 3x−2 = {3*(a+delta+1)-2} e informe 2x+3.'
            # 3x−2 = 3*(a+delta+1)+1 => x=a+delta+1
            x=a+delta+1
            result=2*x+3
            wrong=(result+2,result-2,3*x+3)
        elif kind == 8:
            a=n+7
            b=n%10+4
            result=2*a*b
            subject='Geometria espacial'
            question=f'{case}: cilindro com raio {a} cm e altura {b} cm. Qual é o valor de V/π em cm³?'
            result=a*a*b
            wrong=(a*b,2*a*b,(a+b)*a)
        else:
            n1,n2,n3=5+n%13,8+n%11,11+n%17
            m1,m2,m3=n+8,n+19,n+25
            w=Fraction(n1*m1+n2*m2+n3*m3,n1+n2+n3)
            result=f'{float(w):.2f}'
            subject='Estatística descritiva'
            question=f'{case}: calcule a média ponderada dos três grupos da tabela, com duas casas decimais.'
            wrong=(f'{float(w)+0.50:.2f}',f'{float(w)+1:.2f}',f'{float(w)-1:.2f}')
            visual={'kind':'table','title':'PESQUISA DE DESEMPENHO',
                    'subtitle':'Média de avaliações por população',
                    'columns':['Grupo','N','Média'],
                    'rows':[['A',str(n1),str(m1)],['B',str(n2),str(m2)],['C',str(n3),str(m3)]],
                    'note':'Leve em conta a quantidade de indivíduos em cada grupo.'}

    opts, correct = _choices(result, wrong, sequence)
    return {'tier':tier,'category':subject,'question':question,'options':opts,
            'correct':correct,'visual':visual}
