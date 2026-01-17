#!/usr/bin/env python3
"""
MCP Server for Odoo Development
Provides tools for analyzing Odoo codebase structure using AST parsing.
"""

import os
import sys
import json
import ast
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import List, Dict, Any, Optional
import argparse
import asyncio

from mcp.server import Server, NotificationOptions
from mcp.server.models import InitializationOptions
import mcp.server.stdio
from mcp.types import Tool, TextContent

# Initialize MCP server
server = Server("odoo-mcp-server")


# Global configuration
class Config:
    odoo_path: Optional[Path] = None
    addons_paths: List[Path] = []
    odoo_core_path: Optional[Path] = None


config = Config()


def parse_args():
    """Parse command line arguments"""
    parser = argparse.ArgumentParser(description='Odoo MCP Server')
    parser.add_argument('--odoo-path', type=str, help='Path to Odoo installation')
    parser.add_argument('--addons-paths', type=str, help='JSON array of addons paths')
    parser.add_argument('--odoo-core-path', type=str, help='Path to Odoo core library')

    args, unknown = parser.parse_known_args()

    if args.odoo_path:
        config.odoo_path = Path(args.odoo_path).resolve()

    if args.addons_paths:
        try:
            paths = json.loads(args.addons_paths)
            config.addons_paths = [Path(p).resolve() for p in paths]
        except json.JSONDecodeError as e:
            print(f"Error parsing addons-paths JSON: {e}", file=sys.stderr)

    if args.odoo_core_path:
        config.odoo_core_path = Path(args.odoo_core_path).resolve()

    # Auto-detect paths if not provided
    if config.odoo_path and not config.odoo_core_path:
        config.odoo_core_path = find_odoo_core_path(config.odoo_path)

    if config.odoo_path and not config.addons_paths:
        config.addons_paths = find_addons_paths(config.odoo_path)


def find_odoo_core_path(base_path: Path) -> Optional[Path]:
    """Auto-detect Odoo core library path"""
    candidates = [
        base_path / "odoo",
        base_path / "openerp",
        base_path / "odoo" / "odoo",
    ]

    for candidate in candidates:
        if (candidate / "models.py").exists() and (candidate / "fields.py").exists():
            return candidate

    # Deep search
    for root, dirs, files in os.walk(base_path):
        if "models.py" in files and "fields.py" in files and "api.py" in files:
            return Path(root)

    return None


def find_addons_paths(base_path: Path) -> List[Path]:
    """Auto-detect addons paths - finds all folders starting with 'addons'"""
    addons_paths = []

    # Search for all directories starting with "addons" in the base path
    for item in base_path.iterdir():
        if item.is_dir() and item.name.lower().startswith('addons'):
            addons_paths.append(item.resolve())

    # Also check common nested locations
    nested_candidates = [
        base_path / "odoo" / "addons",
        base_path / "openerp" / "addons",
    ]

    for candidate in nested_candidates:
        if candidate.exists() and candidate.is_dir():
            addons_paths.append(candidate.resolve())

    # Search for directories starting with "addons" in first-level subdirectories
    for item in base_path.iterdir():
        if item.is_dir() and item.name in ['odoo', 'openerp', 'src']:
            for subitem in item.iterdir():
                if subitem.is_dir() and subitem.name.lower().startswith('addons'):
                    addons_paths.append(subitem.resolve())

    # Check odoo.conf for additional paths
    conf_file = base_path / "odoo.conf"
    if conf_file.exists():
        try:
            with open(conf_file, 'r') as f:
                for line in f:
                    if line.strip().startswith('addons_path'):
                        paths_str = line.split('=', 1)[1].strip()
                        for path_str in paths_str.split(','):
                            path = Path(path_str.strip())
                            if not path.is_absolute():
                                path = base_path / path
                            if path.exists():
                                addons_paths.append(path.resolve())
        except Exception:
            pass

    # Remove duplicates while preserving order
    seen = set()
    unique_paths = []
    for path in addons_paths:
        if path not in seen:
            seen.add(path)
            unique_paths.append(path)

    return unique_paths


def find_module_path(module_name: str) -> Optional[Path]:
    """Find module by name in addons paths"""
    for addons_path in config.addons_paths:
        module_path = addons_path / module_name
        manifest = module_path / "__manifest__.py"
        if not manifest.exists():
            manifest = module_path / "__openerp__.py"

        if module_path.exists() and manifest.exists():
            return module_path

    return None


def read_manifest(module_path: Path) -> Dict[str, Any]:
    """Read and parse module manifest"""
    for manifest_name in ["__manifest__.py", "__openerp__.py"]:
        manifest_path = module_path / manifest_name
        if manifest_path.exists():
            try:
                with open(manifest_path, 'r', encoding='utf-8') as f:
                    content = f.read()
                    # Safe eval of manifest
                    manifest = eval(content, {'__builtins__': {}})
                    return manifest
            except Exception as e:
                return {"error": str(e)}

    return {}


class OdooModelVisitor(ast.NodeVisitor):
    """AST visitor to extract Odoo model information"""

    def __init__(self, source_file: str):
        self.models = []
        self.source_file = source_file
        self.current_class = None
        self.current_fields = []

    def visit_ClassDef(self, node):
        """Visit class definitions"""
        # Check if it's an Odoo model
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

            # Extract model attributes
            model_info = {
                'name': node.name,
                'technical_name': None,
                'description': None,
                'inherits': [],
                'fields': [],
                'methods': [],
                'file': self.source_file
            }

            # Parse class body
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
                            # Check if it's a field definition
                            elif isinstance(item.value, ast.Call):
                                if isinstance(item.value.func, ast.Attribute):
                                    if item.value.func.attr in ['Char', 'Text', 'Integer', 'Float',
                                                                'Boolean', 'Date', 'Datetime',
                                                                'Many2one', 'One2many', 'Many2many',
                                                                'Selection', 'Binary', 'Html']:
                                        field_info = self._parse_field(target.id, item.value)
                                        model_info['fields'].append(field_info)

                elif isinstance(item, ast.FunctionDef):
                    # Extract method names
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

        # Parse field arguments
        for keyword in call_node.keywords:
            if isinstance(keyword.value, ast.Constant):
                field_info['parameters'][keyword.arg] = keyword.value.value
            elif isinstance(keyword.value, ast.Name):
                field_info['parameters'][keyword.arg] = keyword.value.id
            elif isinstance(keyword.value, ast.Attribute):
                field_info['parameters'][keyword.arg] = f"{keyword.value.value.id}.{keyword.value.attr}"

        return field_info


def parse_python_file(file_path: Path) -> List[Dict[str, Any]]:
    """Parse Python file using AST to extract models"""
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            content = f.read()

        tree = ast.parse(content, filename=str(file_path))
        visitor = OdooModelVisitor(file_path.name)
        visitor.visit(tree)

        return visitor.models
    except Exception as e:
        return [{"error": str(e), "file": str(file_path)}]


def parse_xml_views(file_path: Path) -> List[Dict[str, Any]]:
    """Parse XML file for views and records"""
    views = []

    try:
        tree = ET.parse(file_path)
        root = tree.getroot()

        for record in root.findall('.//record'):
            record_info = {
                'id': record.get('id', ''),
                'model': record.get('model', ''),
                'file': file_path.name,
                'fields': {}
            }

            # Extract field values
            for field in record.findall('field'):
                field_name = field.get('name', '')
                if field_name:
                    if field.text:
                        record_info['fields'][field_name] = field.text.strip()
                    elif field.get('ref'):
                        record_info['fields'][field_name] = f"ref:{field.get('ref')}"
                    elif field.get('eval'):
                        record_info['fields'][field_name] = f"eval:{field.get('eval')}"

            views.append(record_info)

    except Exception as e:
        return [{"error": str(e), "file": str(file_path)}]

    return views


def explore_core_file(file_path: Path, max_lines: int = 100) -> Dict[str, Any]:
    """Explore Odoo core file structure using AST"""
    if not file_path.exists():
        return {"error": f"File not found: {file_path}"}

    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            content = f.read()

        tree = ast.parse(content, filename=str(file_path))

        classes = []
        functions = []
        imports = []

        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                bases = []
                for base in node.bases:
                    if isinstance(base, ast.Name):
                        bases.append(base.id)
                    elif isinstance(base, ast.Attribute):
                        bases.append(f"{base.value.id}.{base.attr}")

                class_methods = [
                    m.name for m in node.body
                    if isinstance(m, ast.FunctionDef)
                ]

                classes.append({
                    'name': node.name,
                    'bases': bases,
                    'methods': class_methods[:20]  # Limit methods
                })

            elif isinstance(node, ast.FunctionDef) and node.col_offset == 0:
                functions.append(node.name)

            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imports.append(f"import {alias.name}")
                else:
                    module = node.module or ''
                    names = ', '.join([alias.name for alias in node.names])
                    imports.append(f"from {module} import {names}")

        # Get file preview
        lines = content.split('\n')

        return {
            'name': file_path.name,
            'path': str(file_path),
            'size': file_path.stat().st_size,
            'line_count': len(lines),
            'preview': '\n'.join(lines[:max_lines]),
            'classes': classes[:30],
            'functions': functions[:30],
            'imports': imports[:30]
        }

    except Exception as e:
        return {"error": str(e)}


@server.list_tools()
async def handle_list_tools() -> List[Tool]:
    """List available tools"""
    return [
        Tool(
            name="get_config",
            description="Get current Odoo MCP server configuration",
            inputSchema={
                "type": "object",
                "properties": {}
            }
        ),
        Tool(
            name="list_modules",
            description="List all available Odoo modules in addons paths",
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of modules to return",
                        "default": 50
                    }
                }
            }
        ),
        Tool(
            name="find_module",
            description="Find a module by name and get its manifest",
            inputSchema={
                "type": "object",
                "properties": {
                    "module_name": {
                        "type": "string",
                        "description": "Name of the module to find"
                    }
                },
                "required": ["module_name"]
            }
        ),
        Tool(
            name="get_module_models",
            description="Get all models in a module with their fields and methods",
            inputSchema={
                "type": "object",
                "properties": {
                    "module_name": {
                        "type": "string",
                        "description": "Name of the module"
                    }
                },
                "required": ["module_name"]
            }
        ),
        Tool(
            name="get_module_views",
            description="Get all views in a module",
            inputSchema={
                "type": "object",
                "properties": {
                    "module_name": {
                        "type": "string",
                        "description": "Name of the module"
                    }
                },
                "required": ["module_name"]
            }
        ),
        Tool(
            name="get_model_details",
            description="Get detailed information about a specific model including all fields",
            inputSchema={
                "type": "object",
                "properties": {
                    "model_name": {
                        "type": "string",
                        "description": "Technical name of the model (e.g., 'res.partner')"
                    },
                    "module_name": {
                        "type": "string",
                        "description": "Optional: restrict search to specific module"
                    }
                },
                "required": ["model_name"]
            }
        ),
        Tool(
            name="get_model_views",
            description="Get all views for a specific model",
            inputSchema={
                "type": "object",
                "properties": {
                    "model_name": {
                        "type": "string",
                        "description": "Technical name of the model (e.g., 'res.partner')"
                    }
                },
                "required": ["model_name"]
            }
        ),
        Tool(
            name="explore_fields_module",
            description="Explore Odoo fields.py core module - shows field types and their implementation",
            inputSchema={
                "type": "object",
                "properties": {
                    "max_lines": {
                        "type": "integer",
                        "description": "Maximum preview lines",
                        "default": 100
                    }
                }
            }
        ),
        Tool(
            name="explore_models_module",
            description="Explore Odoo models.py core module - shows base model classes and ORM methods",
            inputSchema={
                "type": "object",
                "properties": {
                    "max_lines": {
                        "type": "integer",
                        "description": "Maximum preview lines",
                        "default": 100
                    }
                }
            }
        ),
        Tool(
            name="explore_api_module",
            description="Explore Odoo api.py core module - shows decorators and API methods",
            inputSchema={
                "type": "object",
                "properties": {
                    "max_lines": {
                        "type": "integer",
                        "description": "Maximum preview lines",
                        "default": 100
                    }
                }
            }
        ),
        Tool(
            name="get_file_content",
            description="Get content of any file in Odoo installation",
            inputSchema={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Relative path from Odoo root or absolute path"
                    },
                    "max_lines": {
                        "type": "integer",
                        "description": "Maximum lines to return",
                        "default": 200
                    }
                },
                "required": ["file_path"]
            }
        )
    ]


@server.call_tool()
async def handle_call_tool(name: str, arguments: Dict[str, Any]) -> List[TextContent]:
    """Handle tool calls"""

    if name == "get_config":
        info = "Odoo MCP Server Configuration:\n\n"
        info += f"Odoo Path: {config.odoo_path or 'Not configured'}\n"
        info += f"Odoo Core Path: {config.odoo_core_path or 'Not configured'}\n"
        info += f"\nAddons Paths ({len(config.addons_paths)}):\n"
        for i, path in enumerate(config.addons_paths, 1):
            info += f"  {i}. {path}\n"

        if config.odoo_core_path and config.odoo_core_path.exists():
            core_files = [f.name for f in config.odoo_core_path.glob("*.py") if f.is_file()]
            info += f"\nCore modules available: {', '.join(core_files[:10])}\n"

        return [TextContent(type="text", text=info)]

    elif name == "list_modules":
        if not config.addons_paths:
            return [TextContent(type="text", text="No addons paths configured")]

        limit = arguments.get("limit", 500)
        modules = []

        for addons_path in config.addons_paths:
            if not addons_path.exists():
                continue

            for item in addons_path.iterdir():
                if item.is_dir():
                    manifest = item / "__manifest__.py"
                    if not manifest.exists():
                        manifest = item / "__openerp__.py"

                    if manifest.exists():
                        modules.append({
                            'name': item.name,
                            'path': str(item),
                            'addons_path': str(addons_path)
                        })

        modules = modules[:limit]

        result = f"Found {len(modules)} modules:\n\n"
        for mod in modules:
            result += f"• {mod['name']}\n  Path: {mod['path']}\n\n"

        return [TextContent(type="text", text=result)]

    elif name == "find_module":
        module_name = arguments["module_name"]
        module_path = find_module_path(module_name)

        if not module_path:
            return [TextContent(
                type="text",
                text=f"Module '{module_name}' not found in addons paths"
            )]

        manifest = read_manifest(module_path)

        result = f"Module: {module_name}\n"
        result += f"Path: {module_path}\n\n"
        result += "Manifest:\n"
        result += json.dumps(manifest, indent=2, default=str)

        return [TextContent(type="text", text=result)]

    elif name == "get_module_models":
        module_name = arguments["module_name"]
        module_path = find_module_path(module_name)

        if not module_path:
            return [TextContent(
                type="text",
                text=f"Module '{module_name}' not found"
            )]

        models = []

        # Check models directory
        models_dir = module_path / "models"
        if models_dir.exists():
            for py_file in models_dir.glob("*.py"):
                if py_file.name != "__init__.py":
                    models.extend(parse_python_file(py_file))

        # Check root directory
        for py_file in module_path.glob("*.py"):
            if py_file.name not in ["__init__.py", "__manifest__.py", "__openerp__.py"]:
                models.extend(parse_python_file(py_file))

        if not models:
            return [TextContent(
                type="text",
                text=f"No models found in module '{module_name}'"
            )]

        result = f"Models in module '{module_name}':\n\n"
        for model in models:
            if "error" in model:
                result += f"Error in {model.get('file', 'unknown')}: {model['error']}\n\n"
                continue

            result += f"Class: {model['name']}\n"
            result += f"Technical Name: {model['technical_name'] or 'Not defined'}\n"
            if model['description']:
                result += f"Description: {model['description']}\n"
            if model['inherits']:
                result += f"Inherits: {', '.join(model['inherits'])}\n"
            result += f"File: {model['file']}\n"

            if model['fields']:
                result += f"\nFields ({len(model['fields'])}):\n"
                for field in model['fields']:
                    result += f"  • {field['name']} ({field['type']})\n"
                    for key, value in field['parameters'].items():
                        result += f"      {key}: {value}\n"

            if model['methods']:
                result += f"\nMethods: {', '.join(model['methods'][:10])}\n"

            result += "\n" + "-" * 60 + "\n\n"

        return [TextContent(type="text", text=result)]

    elif name == "get_module_views":
        module_name = arguments["module_name"]
        module_path = find_module_path(module_name)

        if not module_path:
            return [TextContent(
                type="text",
                text=f"Module '{module_name}' not found"
            )]

        views = []

        # Check views directory
        views_dir = module_path / "views"
        if views_dir.exists():
            for xml_file in views_dir.glob("*.xml"):
                views.extend(parse_xml_views(xml_file))

        # Check root directory
        for xml_file in module_path.glob("*.xml"):
            views.extend(parse_xml_views(xml_file))

        if not views:
            return [TextContent(
                type="text",
                text=f"No views found in module '{module_name}'"
            )]

        result = f"Views in module '{module_name}':\n\n"
        for view in views:
            if "error" in view:
                result += f"Error in {view.get('file', 'unknown')}: {view['error']}\n\n"
                continue

            result += f"ID: {view['id']}\n"
            result += f"Model: {view['model']}\n"
            result += f"File: {view['file']}\n"

            if view['fields']:
                result += "Fields:\n"
                for key, value in view['fields'].items():
                    result += f"  {key}: {value[:100]}\n"

            result += "\n" + "-" * 60 + "\n\n"

        return [TextContent(type="text", text=result)]

    elif name == "get_model_details":
        model_name = arguments["model_name"]
        module_name = arguments.get("module_name")

        search_paths = []
        if module_name:
            module_path = find_module_path(module_name)
            if module_path:
                search_paths.append(module_path)
        else:
            for addons_path in config.addons_paths:
                for item in addons_path.iterdir():
                    if item.is_dir():
                        search_paths.append(item)

        found_models = []

        for module_path in search_paths:
            models_dir = module_path / "models"
            search_dirs = [models_dir] if models_dir.exists() else [module_path]

            for search_dir in search_dirs:
                for py_file in search_dir.glob("*.py"):
                    if py_file.name == "__init__.py":
                        continue

                    models = parse_python_file(py_file)
                    for model in models:
                        if model.get('technical_name') == model_name or model.get('name') == model_name:
                            model['module'] = module_path.name
                            found_models.append(model)

        if not found_models:
            return [TextContent(
                type="text",
                text=f"Model '{model_name}' not found"
            )]

        result = f"Model Details: {model_name}\n\n"

        for model in found_models:
            result += f"Module: {model['module']}\n"
            result += f"Class: {model['name']}\n"
            result += f"Technical Name: {model['technical_name']}\n"

            if model['description']:
                result += f"Description: {model['description']}\n"

            if model['inherits']:
                result += f"Inherits: {', '.join(model['inherits'])}\n"

            result += f"File: {model['file']}\n\n"

            if model['fields']:
                result += f"Fields ({len(model['fields'])}):\n"
                for field in model['fields']:
                    result += f"\n  {field['name']} - {field['type']}\n"
                    for key, value in field['parameters'].items():
                        result += f"    {key}: {value}\n"

            if model['methods']:
                result += f"\nMethods ({len(model['methods'])}):\n"
                result += "  " + ", ".join(model['methods']) + "\n"

            result += "\n" + "=" * 60 + "\n\n"

        return [TextContent(type="text", text=result)]

    elif name == "get_model_views":
        model_name = arguments["model_name"]

        views = []

        for addons_path in config.addons_paths:
            for module_path in addons_path.iterdir():
                if not module_path.is_dir():
                    continue

                views_dir = module_path / "views"
                search_dirs = [views_dir] if views_dir.exists() else [module_path]

                for search_dir in search_dirs:
                    for xml_file in search_dir.glob("*.xml"):
                        xml_views = parse_xml_views(xml_file)
                        for view in xml_views:
                            if view.get('model') == model_name:
                                view['module'] = module_path.name
                                views.append(view)

        if not views:
            return [TextContent(
                type="text",
                text=f"No views found for model '{model_name}'"
            )]

        result = f"Views for model '{model_name}':\n\n"

        for view in views:
            result += f"Module: {view['module']}\n"
            result += f"ID: {view['id']}\n"
            result += f"File: {view['file']}\n"

            if view['fields']:
                result += "Fields:\n"
                for key, value in view['fields'].items():
                    result += f"  {key}: {value[:200]}\n"

            result += "\n" + "-" * 60 + "\n\n"

        return [TextContent(type="text", text=result)]

    elif name == "explore_fields_module":
        if not config.odoo_core_path:
            return [TextContent(
                type="text",
                text="Odoo core path not configured"
            )]

        fields_file = config.odoo_core_path / "fields.py"
        if not fields_file.exists():
            return [TextContent(
                type="text",
                text=f"fields.py not found at {config.odoo_core_path}"
            )]

        max_lines = arguments.get("max_lines", 100)
        file_info = explore_core_file(fields_file, max_lines)

        if "error" in file_info:
            return [TextContent(type="text", text=f"Error: {file_info['error']}")]

        result = f"Odoo fields.py Module\n"
        result += f"Path: {file_info['path']}\n"
        result += f"Size: {file_info['size']} bytes\n"
        result += f"Lines: {file_info['line_count']}\n\n"

        result += f"Classes ({len(file_info['classes'])}):\n"
        for cls in file_info['classes']:
            result += f"  • {cls['name']}"
            if cls['bases']:
                result += f" (extends: {', '.join(cls['bases'])})"
            result += "\n"
            if cls['methods'][:5]:
                result += f"    Methods: {', '.join(cls['methods'][:5])}\n"

        result += f"\nTop-level Functions ({len(file_info['functions'])}):\n"
        result += "  " + ", ".join(file_info['functions'][:15]) + "\n"

        result += f"\nImports ({len(file_info['imports'])}):\n"
        for imp in file_info['imports'][:10]:
            result += f"  {imp}\n"

        result += f"\n{'=' * 60}\n"
        result += "File Preview (first {max_lines} lines):\n"
        result += f"{'=' * 60}\n\n"
        result += file_info['preview']

        return [TextContent(type="text", text=result)]

    elif name == "explore_models_module":
        if not config.odoo_core_path:
            return [TextContent(
                type="text",
                text="Odoo core path not configured"
            )]

        models_file = config.odoo_core_path / "models.py"
        if not models_file.exists():
            return [TextContent(
                type="text",
                text=f"models.py not found at {config.odoo_core_path}"
            )]

        max_lines = arguments.get("max_lines", 100)
        file_info = explore_core_file(models_file, max_lines)

        if "error" in file_info:
            return [TextContent(type="text", text=f"Error: {file_info['error']}")]

        result = f"Odoo models.py Module\n"
        result += f"Path: {file_info['path']}\n"
        result += f"Size: {file_info['size']} bytes\n"
        result += f"Lines: {file_info['line_count']}\n\n"

        result += f"Classes ({len(file_info['classes'])}):\n"
        for cls in file_info['classes']:
            result += f"  • {cls['name']}"
            if cls['bases']:
                result += f" (extends: {', '.join(cls['bases'])})"
            result += "\n"
            if cls['methods'][:5]:
                result += f"    Key methods: {', '.join(cls['methods'][:5])}\n"

        result += f"\nTop-level Functions ({len(file_info['functions'])}):\n"
        result += "  " + ", ".join(file_info['functions'][:15]) + "\n"

        result += f"\nImports ({len(file_info['imports'])}):\n"
        for imp in file_info['imports'][:10]:
            result += f"  {imp}\n"

        result += f"\n{'=' * 60}\n"
        result += f"File Preview (first {max_lines} lines):\n"
        result += f"{'=' * 60}\n\n"
        result += file_info['preview']

        return [TextContent(type="text", text=result)]

    elif name == "explore_api_module":
        if not config.odoo_core_path:
            return [TextContent(
                type="text",
                text="Odoo core path not configured"
            )]

        api_file = config.odoo_core_path / "api.py"
        if not api_file.exists():
            return [TextContent(
                type="text",
                text=f"api.py not found at {config.odoo_core_path}"
            )]

        max_lines = arguments.get("max_lines", 100)
        file_info = explore_core_file(api_file, max_lines)

        if "error" in file_info:
            return [TextContent(type="text", text=f"Error: {file_info['error']}")]

        result = f"Odoo api.py Module\n"
        result += f"Path: {file_info['path']}\n"
        result += f"Size: {file_info['size']} bytes\n"
        result += f"Lines: {file_info['line_count']}\n\n"

        result += f"Classes ({len(file_info['classes'])}):\n"
        for cls in file_info['classes']:
            result += f"  • {cls['name']}"
            if cls['bases']:
                result += f" (extends: {', '.join(cls['bases'])})"
            result += "\n"
            if cls['methods'][:5]:
                result += f"    Methods: {', '.join(cls['methods'][:5])}\n"

        result += f"\nDecorators & Functions ({len(file_info['functions'])}):\n"
        result += "  " + ", ".join(file_info['functions'][:20]) + "\n"

        result += f"\nImports ({len(file_info['imports'])}):\n"
        for imp in file_info['imports'][:10]:
            result += f"  {imp}\n"

        result += f"\n{'=' * 60}\n"
        result += f"File Preview (first {max_lines} lines):\n"
        result += f"{'=' * 60}\n\n"
        result += file_info['preview']

        return [TextContent(type="text", text=result)]

    elif name == "get_file_content":
        file_path_str = arguments["file_path"]
        max_lines = arguments.get("max_lines", 200)

        # Try to resolve path
        file_path = Path(file_path_str)

        if not file_path.is_absolute():
            # Try relative to odoo_path
            if config.odoo_path:
                file_path = config.odoo_path / file_path_str

            # Try relative to odoo_core_path
            if not file_path.exists() and config.odoo_core_path:
                file_path = config.odoo_core_path / file_path_str

            # Try in addons paths
            if not file_path.exists():
                for addons_path in config.addons_paths:
                    test_path = addons_path / file_path_str
                    if test_path.exists():
                        file_path = test_path
                        break

        if not file_path.exists():
            return [TextContent(
                type="text",
                text=f"File not found: {file_path_str}"
            )]

        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                lines = f.readlines()

            content = ''.join(lines[:max_lines])

            result = f"File: {file_path}\n"
            result += f"Size: {file_path.stat().st_size} bytes\n"
            result += f"Total Lines: {len(lines)}\n"
            result += f"Showing: {min(max_lines, len(lines))} lines\n\n"
            result += f"{'=' * 60}\n\n"
            result += content

            if len(lines) > max_lines:
                result += f"\n\n... (truncated, {len(lines) - max_lines} more lines)"

            return [TextContent(type="text", text=result)]

        except Exception as e:
            return [TextContent(
                type="text",
                text=f"Error reading file: {str(e)}"
            )]

    return [TextContent(type="text", text=f"Unknown tool: {name}")]


async def main():
    """Main entry point"""
    # Parse command line arguments
    parse_args()

    # Log configuration to stderr
    print(f"Odoo MCP Server Starting...", file=sys.stderr)
    print(f"Odoo Path: {config.odoo_path}", file=sys.stderr)
    print(f"Core Path: {config.odoo_core_path}", file=sys.stderr)
    print(f"Addons Paths: {len(config.addons_paths)}", file=sys.stderr)

    # Run the server
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name="odoo-mcp-server",
                server_version="1.0.0",
                capabilities=server.get_capabilities(
                    notification_options=NotificationOptions(),
                    experimental_capabilities={},
                )
            )
        )


if __name__ == "__main__":
    asyncio.run(main())