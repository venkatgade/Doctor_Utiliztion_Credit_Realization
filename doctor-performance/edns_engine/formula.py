import ast
from collections import defaultdict, deque
from decimal import Decimal


class FormulaDslError(Exception):
    pass


SAFE_FUNCTIONS = {
    "safe_divide",
    "coalesce",
    "nullif",
    "round",
    "min",
    "max",
    "abs",
}


class FormulaCompiler:
    @staticmethod
    def parse(expression):
        if expression is None:
            return None
        if isinstance(expression, dict):
            # Some KpiVersion.formula_dsl nodes reuse MeasureVersion.expression_dsl's own
            # aggregation-shorthand shape ({"measure": "x", "operator": "sum"}, meaning "the
            # named measure's already-aggregated value") instead of the plain {"operator":
            # "ref", "name": "x"} every other node uses -- DOCTOR_CONSULTATION_UTIL's formula is
            # the one active KPI seeded this way. Neither compile_sql nor evaluate previously
            # recognized "sum"/"avg"/etc as a real operator, so this KPI crashed the entire
            # _compute_kpis pass (uncaught, aborting the whole recompute transaction) the first
            # time a full run actually reached it.
            if "measure" in expression and expression.get("operator") in {"sum", "avg", "count", "count_distinct", "min", "max"}:
                return {"operator": "ref", "name": expression["measure"]}
            return expression
        if isinstance(expression, (int, float, Decimal)):
            return {"operator": "literal", "value": float(expression)}
        if not isinstance(expression, str):
            raise FormulaDslError(f"Unsupported expression type: {type(expression)!r}")
        tree = ast.parse(expression, mode="eval")
        return FormulaCompiler._ast_to_dsl(tree.body)

    @staticmethod
    def _ast_to_dsl(node):
        if isinstance(node, ast.Constant):
            return {"operator": "literal", "value": node.value}
        if isinstance(node, ast.Name):
            return {"operator": "ref", "name": node.id}
        if isinstance(node, ast.BinOp):
            op = {
                ast.Add: "add",
                ast.Sub: "subtract",
                ast.Mult: "multiply",
                ast.Div: "divide",
                ast.Mod: "mod",
            }.get(type(node.op))
            if not op:
                raise FormulaDslError(f"Unsupported operator: {ast.dump(node.op)}")
            return {"operator": op, "arguments": [FormulaCompiler._ast_to_dsl(node.left), FormulaCompiler._ast_to_dsl(node.right)]}
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return {"operator": "negate", "arguments": [FormulaCompiler._ast_to_dsl(node.operand)]}
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in SAFE_FUNCTIONS:
                raise FormulaDslError("Unsupported function call in formula DSL.")
            return {"operator": node.func.id, "arguments": [FormulaCompiler._ast_to_dsl(arg) for arg in node.args]}
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and len(node.comparators) == 1:
            op = {
                ast.Gt: "gt",
                ast.GtE: "gte",
                ast.Lt: "lt",
                ast.LtE: "lte",
                ast.Eq: "eq",
                ast.NotEq: "neq",
            }.get(type(node.ops[0]))
            if not op:
                raise FormulaDslError("Unsupported comparison in formula DSL.")
            return {"operator": op, "arguments": [FormulaCompiler._ast_to_dsl(node.left), FormulaCompiler._ast_to_dsl(node.comparators[0])]}
        raise FormulaDslError(f"Unsupported formula AST: {ast.dump(node)}")

    @staticmethod
    def compile_sql(node):
        node = FormulaCompiler.parse(node)
        op = node.get("operator")
        args = [FormulaCompiler.compile_sql(arg) for arg in node.get("arguments", [])]
        if op == "literal":
            return repr(node.get("value"))
        if op == "ref":
            return node.get("name")
        if op == "add":
            return f"({args[0]} + {args[1]})"
        if op == "subtract":
            return f"({args[0]} - {args[1]})"
        if op == "multiply":
            return f"({args[0]} * {args[1]})"
        if op == "divide":
            return f"({args[0]} / NULLIF({args[1]}, 0))"
        if op == "safe_divide":
            return f"COALESCE(({args[0]} / NULLIF({args[1]}, 0)), 0)"
        if op == "nullif":
            return f"NULLIF({args[0]}, {args[1]})"
        if op == "coalesce":
            return f"COALESCE({', '.join(args)})"
        if op == "round":
            return f"ROUND({args[0]}, {args[1]})"
        if op == "min":
            return f"LEAST({', '.join(args)})"
        if op == "max":
            return f"GREATEST({', '.join(args)})"
        if op == "abs":
            return f"ABS({args[0]})"
        if op == "negate":
            return f"(-{args[0]})"
        if op in {"gt", "gte", "lt", "lte", "eq", "neq"}:
            sql_op = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "eq": "=", "neq": "<>"}[op]
            return f"({args[0]} {sql_op} {args[1]})"
        raise FormulaDslError(f"Cannot compile SQL for operator '{op}'.")

    @staticmethod
    def evaluate(node, context):
        node = FormulaCompiler.parse(node)
        op = node.get("operator")
        args = [FormulaCompiler.evaluate(arg, context) for arg in node.get("arguments", [])]
        if op == "literal":
            return node.get("value")
        if op == "ref":
            return context.get(node.get("name"), 0)
        if op == "add":
            return (args[0] or 0) + (args[1] or 0)
        if op == "subtract":
            return (args[0] or 0) - (args[1] or 0)
        if op == "multiply":
            return (args[0] or 0) * (args[1] or 0)
        if op == "divide":
            return (args[0] or 0) / args[1] if args[1] not in {0, None} else 0
        if op == "safe_divide":
            return (args[0] or 0) / args[1] if args[1] not in {0, None} else 0
        if op == "nullif":
            return None if args[0] == args[1] else args[0]
        if op == "coalesce":
            for arg in args:
                if arg not in {None, ""}:
                    return arg
            return None
        if op == "round":
            return round(args[0] or 0, int(args[1] or 0))
        if op == "min":
            values = [a for a in args if a is not None]
            return min(values) if values else None
        if op == "max":
            values = [a for a in args if a is not None]
            return max(values) if values else None
        if op == "abs":
            return abs(args[0] or 0)
        if op == "negate":
            return -(args[0] or 0)
        if op == "gt":
            return (args[0] or 0) > (args[1] or 0)
        if op == "gte":
            return (args[0] or 0) >= (args[1] or 0)
        if op == "lt":
            return (args[0] or 0) < (args[1] or 0)
        if op == "lte":
            return (args[0] or 0) <= (args[1] or 0)
        if op == "eq":
            return args[0] == args[1]
        if op == "neq":
            return args[0] != args[1]
        raise FormulaDslError(f"Cannot evaluate operator '{op}'.")

    @staticmethod
    def references(node):
        node = FormulaCompiler.parse(node)
        refs = set()

        def walk(part):
            op = part.get("operator") if isinstance(part, dict) else None
            if op == "ref":
                refs.add(part.get("name"))
            for child in part.get("arguments", []) if isinstance(part, dict) else []:
                walk(child)

        walk(node)
        return refs


class DependencyScheduler:
    @staticmethod
    def order(nodes):
        dependencies = {key: set(value) for key, value in nodes.items()}
        reverse = defaultdict(set)
        indegree = {key: 0 for key in nodes}
        for key, deps in dependencies.items():
            filtered = {dep for dep in deps if dep in nodes and dep != key}
            dependencies[key] = filtered
            indegree[key] = len(filtered)
            for dep in filtered:
                reverse[dep].add(key)
        queue = deque(sorted([key for key, degree in indegree.items() if degree == 0]))
        ordered = []
        while queue:
            current = queue.popleft()
            ordered.append(current)
            for follower in reverse[current]:
                indegree[follower] -= 1
                if indegree[follower] == 0:
                    queue.append(follower)
        if len(ordered) != len(nodes):
            raise FormulaDslError("Circular dependency detected in formula graph.")
        return ordered
