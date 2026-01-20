import ast
from typing import Dict, Any


class OdooModelVisitor(ast.NodeVisitor):
    """AST visitor to extract Odoo model information"""

    def __init__(self, source_file: str):
        self.models = []
        self.source_file = source_file
        self.current_class = None
        self.current_fields = []

    def visit_ClassDef(self, node):
        """Visit class definitions"""
        is_model = False
        for base in node.bases:
            if isinstance(base, ast.Attribute):
                if base.attr in ['Model', 'TransientModel', 'AbstractModel']:
                    is_model = True
                    break
            elif isinstance(base, ast.Name):
                if base.id in ['Model', 'TransientModel', 'AbstractModel']:
                    is_model = True
                    break

        if is_model:
            self.current_class = node.name
            self.current_fields = []

            model_info = {
                'name': node.name,
                'technical_name': None,
                'description': None,
                'inherits': [],
                'fields': [],
                'methods': [],
                'file': self.source_file
            }

            for item in node.body:
                if isinstance(item, ast.Assign):
                    for target in item.targets:
                        if isinstance(target, ast.Name):
                            if target.id == '_name' and isinstance(item.value, ast.Constant):
                                model_info['technical_name'] = item.value.value
                            elif target.id == '_description' and isinstance(item.value, ast.Constant):
                                model_info['description'] = item.value.value
                            elif target.id == '_inherit':
                                if isinstance(item.value, ast.Constant):
                                    model_info['inherits'] = [item.value.value]
                                elif isinstance(item.value, ast.List):
                                    model_info['inherits'] = [
                                        elt.value for elt in item.value.elts
                                        if isinstance(elt, ast.Constant)
                                    ]
                            elif isinstance(item.value, ast.Call):
                                if isinstance(item.value.func, ast.Attribute):
                                    if item.value.func.attr in ['Char', 'Text', 'Integer', 'Float',
                                                                'Boolean', 'Date', 'Datetime',
                                                                'Many2one', 'One2many', 'Many2many',
                                                                'Selection', 'Binary', 'Html']:
                                        field_info = self._parse_field(target.id, item.value)
                                        model_info['fields'].append(field_info)

                elif isinstance(item, ast.FunctionDef):
                    if not item.name.startswith('_'):
                        model_info['methods'].append(item.name)

            self.models.append(model_info)

        self.generic_visit(node)

    def _parse_field(self, field_name: str, call_node: ast.Call) -> Dict[str, Any]:
        """Parse field definition"""
        field_type = call_node.func.attr if isinstance(call_node.func, ast.Attribute) else 'Unknown'

        field_info = {
            'name': field_name,
            'type': field_type,
            'parameters': {}
        }

        for keyword in call_node.keywords:
            if isinstance(keyword.value, ast.Constant):
                field_info['parameters'][keyword.arg] = keyword.value.value
            elif isinstance(keyword.value, ast.Name):
                field_info['parameters'][keyword.arg] = keyword.value.id
            elif isinstance(keyword.value, ast.Attribute):
                field_info['parameters'][keyword.arg] = f"{keyword.value.value.id}.{keyword.value.attr}"

        return field_info