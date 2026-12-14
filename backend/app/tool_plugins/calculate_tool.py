"""只接受数字和基本四则运算，逐节点计算，不运行输入代码。"""

import ast
import operator
from decimal import Decimal, DecimalException, localcontext

from pydantic import BaseModel, Field

NAME = "calculate"
VERSION = "1.0.0"
DESCRIPTION = "十进制四则运算，支持括号、正负数、加减乘除，精度 28 位有效数字。"


class Args(BaseModel):
    expression: str = Field(min_length=1, max_length=200, pattern=r"^[0-9.()+*/ -]+$")


def run(args: Args) -> str:
    source = args.expression.strip()
    operations = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}

    def compute(node: ast.AST) -> Decimal:
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return Decimal(ast.get_source_segment(source, node))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = compute(node.operand)
            return -value if isinstance(node.op, ast.USub) else value
        if isinstance(node, ast.BinOp) and type(node.op) in operations:
            return operations[type(node.op)](compute(node.left), compute(node.right))
        raise ValueError("仅支持十进制数字和四则运算")

    try:
        with localcontext() as context:
            context.prec = 28
            return str(compute(ast.parse(source, mode="eval").body))
    except (SyntaxError, DecimalException) as exc:
        raise ValueError("算式不合法或除数为零") from exc
