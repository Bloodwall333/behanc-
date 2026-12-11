"""Safe AST evaluator for arithmetic, percentages and simple symbolic equations."""
import ast
from decimal import Decimal, localcontext
import re

class MathInputError(ValueError): pass

def evaluate(expr: str):
    if len(expr)>120:raise MathInputError('expression_too_long')
    tree=ast.parse(expr.replace('^','**'),mode='eval')
    def walk(node):
        if isinstance(node,ast.Expression):return walk(node.body)
        if isinstance(node,ast.Constant) and type(node.value) in (float,int):
            if abs(node.value)>1e15:raise MathInputError('number_too_large')
            return Decimal(str(node.value))
        if isinstance(node,ast.UnaryOp) and isinstance(node.op,(ast.UAdd,ast.USub)):
            v=walk(node.operand);return v if isinstance(node.op,ast.UAdd) else -v
        if isinstance(node,ast.BinOp):
            a,b=walk(node.left),walk(node.right)
            if isinstance(node.op,ast.Add): return a+b
            if isinstance(node.op,ast.Sub): return a-b
            if isinstance(node.op,ast.Mult): return a*b
            if isinstance(node.op,ast.Div): return a/b
            if isinstance(node.op,ast.Pow):
                if b!=int(b) or not -15<=int(b)<=15: raise MathInputError('power_limit')
                return a**int(b)
            if isinstance(node.op,ast.Mod): return a%b
        raise MathInputError('unsafe_expression')
    try:
        with localcontext() as ctx:
            ctx.prec=22
            result=walk(tree)
        if not result.is_finite() or abs(result)>Decimal('1e25'):raise MathInputError('result_too_large')
        return result
    except (ZeroDivisionError,OverflowError,ArithmeticError,SyntaxError,ValueError) as e:
        raise MathInputError('invalid_expression') from e

def fmt(n:Decimal):
    val=format(n.normalize(),'f')
    return '0' if val=='-0' else val

def solve_linear_equation(expr:str)->str|None:
    """Safely parse x-only first-degree equations, without eval or sympify."""
    if len(expr)>90 or expr.count('=')!=1:return None
    if not re.fullmatch(r'[0-9x.,\s+*/^()=\-]+',expr):return None
    try:
        import sympy as sp
    except ImportError:
        return None
    x=sp.Symbol('x')
    def convert(src):
        tree=ast.parse(src.replace('^','**'),mode='eval')
        if sum(1 for _ in ast.walk(tree))>35:raise MathInputError('complexity_limit')
        def visit(node):
            if isinstance(node,ast.Expression):return visit(node.body)
            if isinstance(node,ast.Constant) and type(node.value) in (int,float) and abs(node.value)<1e8:
                return sp.Rational(str(node.value))
            if isinstance(node,ast.Name) and node.id=='x':return x
            if isinstance(node,ast.UnaryOp) and isinstance(node.op,(ast.UAdd,ast.USub)):
                val=visit(node.operand)
                return val if isinstance(node.op,ast.UAdd) else -val
            if isinstance(node,ast.BinOp):
                a,b=visit(node.left),visit(node.right)
                if isinstance(node.op,ast.Add):return a+b
                if isinstance(node.op,ast.Sub):return a-b
                if isinstance(node.op,ast.Mult):return a*b
                if isinstance(node.op,ast.Div):return a/b
                if isinstance(node.op,ast.Pow) and b.is_Integer and -3<=b<=3:return a**b
            raise MathInputError('unsupported_symbolic_expression')
        return visit(tree)
    try:
        a,b=expr.split('=',1)
        diff=convert(a.strip())-convert(b.strip())
        poly=sp.Poly(diff,x)
        if poly.degree()!=1:return None
        solution=-poly.nth(0)/poly.nth(1)
        if len(str(solution))>70:return None
        return f'x = {solution}'
    except (MathInputError,SyntaxError,ValueError,ZeroDivisionError,TypeError,ArithmeticError):return None

def try_solve(text:str)->str|None:
    s=text.strip().lower()
    if '=' in s and 'x' in s:
        equation=re.search(r'([0-9x.,\s+*/^()\-]+\s*=\s*[0-9x.,\s+*/^()\-]+)',s)
        if equation:
            result=solve_linear_equation(equation.group(1).strip())
            if result:return result
    # Percent change between values, including negative changes.
    m=re.search(r'(?:varia[cç][aã]o|mudan[cç]a|redu[cç][aã]o|aumento).*?(-?\d+(?:[.,]\d+)?)\s*(?:para|at[eé]|->)\s*(-?\d+(?:[.,]\d+)?)',s)
    if m:
        a,b=[Decimal(g.replace(',','.')) for g in m.groups()]
        if a==0:return 'A variacao percentual nao e definida com valor inicial zero.'
        p=(b-a)/abs(a)*100
        return f'Variacao percentual: {p.quantize(Decimal("0.01")):.2f}%. Diferença absoluta: {fmt(b-a)}.'
    m=re.search(r'(?<!\d)(\d+(?:[.,]\d+)?)\s*%\s*(?:de|do|dos|da)\s*(\d+(?:[.,]\d+)?)',s)
    if m:
        p,v=[Decimal(g.replace(',','.')) for g in m.groups()]
        return f'{fmt(p)}% de {fmt(v)} = {fmt(p*v/100)}.'
    # Only recognize arithmetic if the text is clearly asking for a calculation.
    m=re.search(r'(?:quanto\s+(?:[eé]|d[aá])|calcule|resolve(?:r)?|resultado\s+de)\s*[:]?\s*([0-9\s.,+*/^()%\-]+)',s)
    if not m and re.fullmatch(r'[0-9\s.,+*/^()%\-]+\??',s):
        m=re.match(r'([0-9\s.,+*/^()%\-]+)',s)
    if not m:return None
    expr=m.group(1).strip().replace(',','.')
    expr=expr.rstrip('?').strip()
    if not re.search(r'[+*/^%\-]',expr) or not re.search(r'\d',expr):return None
    if re.search(r'\d\s*%\s*\d',expr):return None
    try:return f'{expr} = {fmt(evaluate(expr))}'
    except (MathInputError,SyntaxError,ZeroDivisionError):return None
