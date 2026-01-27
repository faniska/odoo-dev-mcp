#!/usr/bin/env python3
"""
MCP Server for Odoo Development with Hybrid Caching and Translation Support
Provides tools for analyzing Odoo codebase with intelligent caching and PO file translation.
"""

import argparse
import ast
import asyncio
import hashlib
import json
import os
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional

import mcp.server.stdio
from mcp.server import Server, NotificationOptions
from mcp.server.models import InitializationOptions
from mcp.types import Tool, TextContent

from OdooModelVisitor import OdooModelVisitor
from ChromaTranslationManager import ChromaTranslationManager as TranslationManager

try:
    import polib
except ImportError:
    polib = None
    print("Warning: polib not installed. Translation features will be disabled.", file=sys.stderr)
    print("Install with: pip install polib", file=sys.stderr)

# Initialize MCP server
server = Server("odoo-mcp-server")


# Global configuration
class Config:
    odoo_path: Optional[Path] = None
    addons_paths: List[Path] = []
    odoo_core_path: Optional[Path] = None
    cache_dir: Optional[Path] = None
    translation_custom_dir: Optional[Path] = None

    # Configurable limits
    default_module_limit: int = 2000
    default_search_limit: int = 20
    default_max_lines: int = 1000
    default_preview_lines: int = 100
    default_view_limit: int = 1000


config = Config()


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

        for record in root.findall('.//record'): # ToDo find only ir.ui.view should be considered as view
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
                    'methods': class_methods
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

        lines = content.split('\n')

        return {
            'name': file_path.name,
            'path': str(file_path),
            'size': file_path.stat().st_size,
            'line_count': len(lines),
            'preview': '\n'.join(lines[:max_lines]),
            'classes': classes,
            'functions': functions,
            'imports': imports,
        }

    except Exception as e:
        return {"error": str(e)}


class CacheManager:
    """Manages hybrid caching with indexing and selective detail caching"""

    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self.index_file = cache_dir / "index.json"
        self.metadata_file = cache_dir / "metadata.json"
        self.models_cache_dir = cache_dir / "models"
        self.views_cache_dir = cache_dir / "views"
        self.modules_cache_dir = cache_dir / "modules"

        # In-memory index for fast lookups
        self.index: Dict[str, Any] = {
            "models": {},
            "modules": {},
            "views": {},
            "files": {}
        }

        self.metadata: Dict[str, Any] = {
            "last_updated": None,
            "odoo_path": None,
            "version": "1.0.0"
        }

        self._ensure_cache_structure()
        self._load_index()

    def _ensure_cache_structure(self):
        """Create cache directory structure"""
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.models_cache_dir.mkdir(exist_ok=True)
        self.views_cache_dir.mkdir(exist_ok=True)
        self.modules_cache_dir.mkdir(exist_ok=True)

    def _load_index(self):
        """Load index from disk into memory"""
        if self.index_file.exists():
            try:
                with open(self.index_file, 'r') as f:
                    self.index = json.load(f)
            except Exception as e:
                print(f"Warning: Could not load index: {e}", file=sys.stderr)

        if self.metadata_file.exists():
            try:
                with open(self.metadata_file, 'r') as f:
                    self.metadata = json.load(f)
            except Exception as e:
                print(f"Warning: Could not load metadata: {e}", file=sys.stderr)

    def _save_index(self):
        """Save index to disk"""
        try:
            with open(self.index_file, 'w') as f:
                json.dump(self.index, f, indent=2)

            self.metadata["last_updated"] = datetime.now().isoformat()
            with open(self.metadata_file, 'w') as f:
                json.dump(self.metadata, f, indent=2)
        except Exception as e:
            print(f"Warning: Could not save index: {e}", file=sys.stderr)

    def _get_file_hash(self, file_path: Path) -> str:
        """Get MD5 hash of file for change detection"""
        try:
            with open(file_path, 'rb') as f:
                return hashlib.md5(f.read()).hexdigest()
        except:
            return ""

    def _is_file_changed(self, file_path: Path) -> bool:
        """Check if file has changed since last cache"""
        file_str = str(file_path)
        current_hash = self._get_file_hash(file_path)

        if file_str not in self.index["files"]:
            return True

        return self.index["files"][file_str] != current_hash

    def needs_rebuild(self) -> bool:
        """Check if cache needs complete rebuild"""
        if not self.index_file.exists():
            return True

        if self.metadata.get("odoo_path") != str(config.odoo_path):
            return True

        return False

    def build_index(self, addons_paths: List[Path]) -> Dict[str, Any]:
        """Build lightweight index of all modules, models, and views"""
        print("Building cache index...", file=sys.stderr)

        stats = {
            "modules": 0,
            "models": 0,
            "views": 0,
            "files": 0
        }

        self.index = {
            "models": {},
            "modules": {},
            "views": {},
            "files": {}
        }

        for addons_path in addons_paths:
            if not addons_path.exists():
                continue

            for module_dir in addons_path.iterdir():
                if not module_dir.is_dir():
                    continue

                manifest_path = module_dir / "__manifest__.py"
                if not manifest_path.exists():
                    manifest_path = module_dir / "__openerp__.py"

                if not manifest_path.exists():
                    continue

                module_name = module_dir.name
                stats["modules"] += 1

                # Index module
                manifest_summary = self._get_manifest_summary(manifest_path)
                self.index["modules"][module_name] = {
                    "path": str(module_dir),
                    "addons_path": str(addons_path),
                    "name": manifest_summary.get("name", module_name),
                    "version": manifest_summary.get("version", ""),
                    "depends": manifest_summary.get("depends", [])
                }

                # Index Python files (models)
                self._index_module_models(module_dir, module_name, stats)

                # Index XML files (views)
                self._index_module_views(module_dir, module_name, stats)

        self.metadata["odoo_path"] = str(config.odoo_path)
        self._save_index()

        print(f"Index built: {stats['modules']} modules, {stats['models']} models, {stats['views']} views",
              file=sys.stderr)

        return stats

    def _get_manifest_summary(self, manifest_path: Path) -> Dict[str, Any]:
        """Get minimal manifest info for index"""
        try:
            with open(manifest_path, 'r', encoding='utf-8') as f:
                content = f.read()
                manifest = eval(content, {'__builtins__': {}})
                return {
                    "name": manifest.get("name", ""),
                    "version": manifest.get("version", ""),
                    "depends": manifest.get("depends", [])
                }
        except:
            return {}

    def _index_module_models(self, module_dir: Path, module_name: str, stats: Dict):
        """Index all models in a module"""
        search_dirs = []

        models_dir = module_dir / "models"
        if models_dir.exists():
            search_dirs.append(models_dir)
        search_dirs.append(module_dir)

        for search_dir in search_dirs:
            for py_file in search_dir.glob("*.py"):
                if py_file.name in ["__init__.py", "__manifest__.py", "__openerp__.py"]:
                    continue

                try:
                    model_defs = self._quick_scan_models(py_file)
                    for model_def in model_defs:
                        model_name = model_def["technical_name"]
                        if model_name:
                            self.index["models"][model_name] = {
                                "module": module_name,
                                "file": str(py_file.relative_to(module_dir)),
                                "class_name": model_def["class_name"],
                                "inherits": model_def.get("inherits", [])
                            }
                            stats["models"] += 1

                    self.index["files"][str(py_file)] = self._get_file_hash(py_file)
                    stats["files"] += 1
                except Exception as e:
                    print(f"Warning: Error scanning {py_file}: {e}", file=sys.stderr)

    def _quick_scan_models(self, py_file: Path) -> List[Dict[str, Any]]:
        """Quick scan of Python file for model definitions (lightweight)"""
        try:
            with open(py_file, 'r', encoding='utf-8') as f:
                content = f.read()

            tree = ast.parse(content, filename=str(py_file))
            models = []

            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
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
                        model_info = {
                            "class_name": node.name,
                            "technical_name": None,
                            "inherits": []
                        }

                        for item in node.body:
                            if isinstance(item, ast.Assign):
                                for target in item.targets:
                                    if isinstance(target, ast.Name):
                                        if target.id == '_name' and isinstance(item.value, ast.Constant):
                                            model_info['technical_name'] = item.value.value
                                        elif target.id == '_inherit':
                                            if isinstance(item.value, ast.Constant):
                                                model_info['inherits'] = [item.value.value]
                                            elif isinstance(item.value, ast.List):
                                                model_info['inherits'] = [
                                                    elt.value for elt in item.value.elts
                                                    if isinstance(elt, ast.Constant)
                                                ]

                        models.append(model_info)

            return models
        except:
            return []

    def _index_module_views(self, module_dir: Path, module_name: str, stats: Dict):
        """Index all views in a module"""
        search_dirs = []

        views_dir = module_dir / "views"
        if views_dir.exists():
            search_dirs.append(views_dir)

        data_dir = module_dir / "data"
        if data_dir.exists():
            search_dirs.append(data_dir)

        search_dirs.append(module_dir)

        for search_dir in search_dirs:
            for xml_file in search_dir.glob("*.xml"):
                try:
                    view_defs = self._quick_scan_views(xml_file)
                    for view_def in view_defs:
                        view_id = f"{module_name}.{view_def['id']}"
                        self.index["views"][view_id] = {
                            "module": module_name,
                            "file": str(xml_file.relative_to(module_dir)),
                            "model": view_def["model"],
                            "record_id": view_def["id"]
                        }
                        stats["views"] += 1

                    self.index["files"][str(xml_file)] = self._get_file_hash(xml_file)
                    stats["files"] += 1
                except Exception as e:
                    print(f"Warning: Error scanning {xml_file}: {e}", file=sys.stderr)

    def _quick_scan_views(self, xml_file: Path) -> List[Dict[str, Any]]:
        """Quick scan of XML file for view definitions (lightweight)"""
        try:
            tree = ET.parse(xml_file)
            root = tree.getroot()

            views = []
            for record in root.findall('.//record'):
                record_id = record.get('id', '')
                model = record.get('model', '')

                if record_id and model:
                    views.append({
                        "id": record_id,
                        "model": model
                    })

            return views
        except:
            return []

    def get_model_info(self, model_name: str) -> Optional[Dict[str, Any]]:
        """Get model info from index"""
        return self.index["models"].get(model_name)

    def search_models(self, query: str) -> List[Dict[str, Any]]:
        """Search models by name"""
        results = []
        query_lower = query.lower()

        for model_name, model_info in self.index["models"].items():
            if query_lower in model_name.lower() or query_lower in model_info.get("module", "").lower():
                results.append({
                    "model_name": model_name,
                    **model_info
                })

        return results

    def get_module_models(self, module_name: str) -> List[str]:
        """Get all models in a module"""
        return [
            model_name for model_name, info in self.index["models"].items()
            if info["module"] == module_name
        ]

    def get_cached_model_details(self, model_name: str) -> Optional[Dict[str, Any]]:
        """Get detailed model info from cache (or parse if needed)"""
        model_info = self.get_model_info(model_name)
        if not model_info:
            return None

        cache_file = self.models_cache_dir / f"{model_name.replace('.', '_')}.json"

        # Check if cache exists and is valid
        module_path = Path(self.index["modules"][model_info["module"]]["path"])
        model_file = module_path / model_info["file"]

        if cache_file.exists() and not self._is_file_changed(model_file):
            try:
                with open(cache_file, 'r') as f:
                    return json.load(f)
            except:
                pass

        # Parse and cache
        return self._cache_model_details(model_name, model_file, cache_file)

    def _cache_model_details(self, model_name: str, model_file: Path, cache_file: Path) -> Dict[str, Any]:
        """Parse model file and cache detailed information"""
        models = parse_python_file(model_file)

        # Find the specific model
        for model in models:
            if model.get("technical_name") == model_name:
                try:
                    with open(cache_file, 'w') as f:
                        json.dump(model, f, indent=2)
                except Exception as e:
                    print(f"Warning: Could not cache model {model_name}: {e}", file=sys.stderr)

                return model

        return {}

    def invalidate_cache(self, file_path: Optional[Path] = None):
        """Invalidate cache for specific file or all"""
        if file_path:
            file_str = str(file_path)
            if file_str in self.index["files"]:
                del self.index["files"][file_str]
        else:
            self.index = {
                "models": {},
                "modules": {},
                "views": {},
                "files": {}
            }

            import shutil
            for cache_dir in [self.models_cache_dir, self.views_cache_dir, self.modules_cache_dir]:
                if cache_dir.exists():
                    shutil.rmtree(cache_dir)
                    cache_dir.mkdir(exist_ok=True)

        self._save_index()

    def get_stats(self) -> Dict[str, Any]:
        """Get cache statistics"""
        return {
            "total_modules": len(self.index["modules"]),
            "total_models": len(self.index["models"]),
            "total_views": len(self.index["views"]),
            "cached_files": len(self.index["files"]),
            "cache_dir": str(self.cache_dir),
            "last_updated": self.metadata.get("last_updated"),
            "cache_size_mb": sum(
                f.stat().st_size for f in self.cache_dir.rglob("*") if f.is_file()
            ) / (1024 * 1024)
        }


# Initialize cache manager and translation manager
cache_manager: Optional[CacheManager] = None
translation_manager: Optional[TranslationManager] = None


def parse_args():
    """Parse command line arguments"""
    parser = argparse.ArgumentParser(description='Odoo MCP Server with Caching and Translations')
    parser.add_argument('--odoo-path', type=str, help='Path to Odoo installation')
    parser.add_argument('--addons-paths', type=str, help='JSON array of addons paths')
    parser.add_argument('--odoo-core-path', type=str, help='Path to Odoo core library')
    parser.add_argument('--cache-dir', type=str, help='Cache directory path', default='.odoo_mcp_cache')
    parser.add_argument('--translation-dir', type=str,
                        help='Custom directory for translation PO files (reads ALL .po files)')

    # Configurable limits
    parser.add_argument('--module-limit', type=int, help='Default limit for module listings', default=500)
    parser.add_argument('--search-limit', type=int, help='Default limit for search results', default=20)
    parser.add_argument('--max-lines', type=int, help='Default max lines for file content', default=200)
    parser.add_argument('--preview-lines', type=int, help='Default preview lines for core modules', default=100)
    parser.add_argument('--view-limit', type=int, help='Default limit for view listings', default=100)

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

    # Set cache directory
    cache_path = Path(args.cache_dir)
    if not cache_path.is_absolute() and config.odoo_path:
        cache_path = config.odoo_path / args.cache_dir
    config.cache_dir = cache_path.resolve()

    # Set translation custom directory
    if args.translation_dir:
        config.translation_custom_dir = Path(args.translation_dir).resolve()

    # Set configurable limits
    config.default_module_limit = args.module_limit
    config.default_search_limit = args.search_limit
    config.default_max_lines = args.max_lines
    config.default_preview_lines = args.preview_lines
    config.default_view_limit = args.view_limit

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
    """Auto-detect addons paths"""
    addons_paths = []

    for item in base_path.iterdir():
        if item.is_dir() and item.name.lower().startswith('addons'):
            addons_paths.append(item.resolve())

    nested_candidates = [
        base_path / "odoo" / "addons",
        base_path / "openerp" / "addons",
    ]

    for candidate in nested_candidates:
        if candidate.exists() and candidate.is_dir():
            addons_paths.append(candidate.resolve())

    for item in base_path.iterdir():
        if item.is_dir() and item.name in ['odoo', 'openerp', 'src']:
            for subitem in item.iterdir():
                if subitem.is_dir() and subitem.name.lower().startswith('addons'):
                    addons_paths.append(subitem.resolve())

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
                    manifest = eval(content, {'__builtins__': {}})
                    return manifest
            except Exception as e:
                return {"error": str(e)}

    return {}


@server.list_tools()
async def handle_list_tools() -> List[Tool]:
    """List available tools with enhanced descriptions for LLM and human understanding"""
    tools = [
        Tool(
            name="get_config",
            description="Get server configuration, cache statistics, and path information. Use this to understand the current Odoo environment setup, get projectPath, check cache status, and see configured limits before running other tools.",
            inputSchema={
                "type": "object",
                "properties": {}
            }
        ),
        Tool(
            name="rebuild_cache",
            description="Force rebuild of the entire Odoo module cache index. Use when: 1) Odoo files have changed, 2) Modules were added/removed, 3) Cache appears outdated, 4) Starting fresh analysis session. This scans all addons paths and indexes modules, models, and views.",
            inputSchema={
                "type": "object",
                "properties": {}
            }
        ),
        Tool(
            name="list_modules",
            description="List all available Odoo modules in configured addons paths. Returns module names, versions, and dependencies. Use to explore what modules are available, check module dependencies, or find specific modules to analyze further.",
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": f"Maximum number of modules to return (default: {config.default_module_limit})"
                    }
                }
            }
        ),
        Tool(
            name="find_module",
            description="Find a specific module by name and retrieve its full manifest file content. Use to get detailed module information including name, version, description, dependencies, author, and module configuration. Essential for understanding module capabilities before development.",
            inputSchema={
                "type": "object",
                "properties": {
                    "module_name": {
                        "type": "string",
                        "description": "Exact name of the Odoo module to find (e.g., 'sale', 'account', 'crm')"
                    }
                },
                "required": ["module_name"]
            }
        ),
        Tool(
            name="get_module_summary",
            description="Get concise summary of a module including its models and views (uses cached index). Faster alternative to detailed analysis. Use for quick overviews, checking if module contains specific models, or getting basic module structure without full parsing.",
            inputSchema={
                "type": "object",
                "properties": {
                    "module_name": {
                        "type": "string",
                        "description": "Name of the module to summarize"
                    }
                },
                "required": ["module_name"]
            }
        ),
        Tool(
            name="get_module_models",
            description="Get complete model information from a module including all fields, methods, and inheritance. Parses Python files to extract Odoo model definitions. Use when you need to understand a module's data structure, field definitions, or available business logic methods for development or debugging.",
            inputSchema={
                "type": "object",
                "properties": {
                    "module_name": {
                        "type": "string",
                        "description": "Name of the module to extract models from"
                    }
                },
                "required": ["module_name"]
            }
        ),
        Tool(
            name="get_module_views",
            description="Extract all XML views from a module including forms, lists, trees, and other UI components. Use to understand module's user interface structure, analyze view hierarchies, or find specific view IDs for customization. Essential for frontend development and UI modifications.",
            inputSchema={
                "type": "object",
                "properties": {
                    "module_name": {
                        "type": "string",
                        "description": "Name of the module to extract views from"
                    },
                    "limit": {
                        "type": "integer",
                        "description": f"Maximum number of views to return (default: {config.default_view_limit})"
                    }
                },
                "required": ["module_name"]
            }
        ),
        Tool(
            name="search_models",
            description="Fast search for Odoo models by name or module using cached index. Use when you know part of a model name but not the exact technical name, or when searching for all models in a specific module. Returns model technical names and locations for further investigation.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search term - can be partial model name (e.g., 'partner'), module name, or exact technical name"
                    },
                    "limit": {
                        "type": "integer",
                        "description": f"Maximum number of results to return (default: {config.default_search_limit})"
                    }
                },
                "required": ["query"]
            }
        ),
        Tool(
            name="get_model_details",
            description="Get comprehensive model information including all fields with parameters, methods, inheritance, and technical details. Uses cache when available for performance. Essential for development tasks, understanding data relationships, field configurations, or when writing code that interacts with specific models.",
            inputSchema={
                "type": "object",
                "properties": {
                    "model_name": {
                        "type": "string",
                        "description": "Technical name of the Odoo model (e.g., 'res.partner', 'sale.order', 'account.move')"
                    }
                },
                "required": ["model_name"]
            }
        ),
        Tool(
            name="get_model_views",
            description="Find all XML views associated with a specific Odoo model across all modules. Use to discover how a model is presented in UI, find view IDs for inheritance, or understand the complete user interface ecosystem for a particular data model.",
            inputSchema={
                "type": "object",
                "properties": {
                    "model_name": {
                        "type": "string",
                        "description": "Technical name of the model to find views for"
                    },
                    "limit": {
                        "type": "integer",
                        "description": f"Maximum number of views to return (default: {config.default_view_limit})"
                    }
                },
                "required": ["model_name"]
            }
        ),
        Tool(
            name="explore_fields_module",
            description="Analyze Odoo's core fields.py module to understand available field types, their parameters, and implementation. Use when you need to know what field types are available, how to configure them, or when debugging field-related issues. Shows class hierarchy and methods for each field type.",
            inputSchema={
                "type": "object",
                "properties": {
                    "max_lines": {
                        "type": "integer",
                        "description": f"Maximum preview lines to show from the file (default: {config.default_preview_lines})"
                    }
                }
            }
        ),
        Tool(
            name="explore_models_module",
            description="Explore Odoo's core models.py module to understand base model classes, ORM methods, and Odoo framework architecture. Essential for understanding how Odoo models work internally, learning about available ORM methods, or debugging complex model-related issues.",
            inputSchema={
                "type": "object",
                "properties": {
                    "max_lines": {
                        "type": "integer",
                        "description": f"Maximum preview lines to show from the file (default: {config.default_preview_lines})"
                    }
                }
            }
        ),
        Tool(
            name="explore_api_module",
            description="Examine Odoo's api.py module to discover available decorators, API methods, and framework utilities. Use when you need to understand Odoo's API decorators (@api.model, @api.depends, etc.) or when writing custom methods that need to follow Odoo conventions.",
            inputSchema={
                "type": "object",
                "properties": {
                    "max_lines": {
                        "type": "integer",
                        "description": f"Maximum preview lines to show from the file (default: {config.default_preview_lines})"
                    }
                }
            }
        ),
        Tool(
            name="get_file_content",
            description="Read and display the content of any file in the Odoo installation. Use to examine specific files, check configurations, view source code, or analyze file structures. Supports relative paths from Odoo root or absolute paths.",
            inputSchema={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Path to the file - can be relative to Odoo root (e.g., 'addons/sale/models/sale.py') or absolute path"
                    },
                    "max_lines": {
                        "type": "integer",
                        "description": f"Maximum lines to return (default: {config.default_max_lines})"
                    }
                },
                "required": ["file_path"]
            }
        ),
    ]

    # Add translation tools if polib is available
    if polib:
        tools.extend([
            Tool(
                name="build_translation_index",
                description="Build or update translation index from PO files for a specific language. Scans all i18n directories and custom directories for PO files. Use before translating terms to populate the translation database. Can process ALL .po files from a custom directory for external translations.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "language": {
                            "type": "string",
                            "description": "ISO language code (e.g., 'ru' for Russian, 'fr' for French, 'de' for German)"
                        },
                        "custom_dir": {
                            "type": "string",
                            "description": "Optional: Absolute path to custom directory containing PO files (e.g., 'C:\\Projects\\translations\\ru\\') - will process ALL .po files in this directory"
                        }
                    },
                    "required": ["language"]
                }
            ),
            Tool(
                name="translate_terms",
                description="Translate a list of terms using the indexed translation database. Supports exact matches and fuzzy matching for similar terms. Use when you need to translate UI strings, error messages, or any text content from one language to another using Odoo's translation system.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "terms": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "List of text terms to translate (msgid values)"
                        },
                        "language": {
                            "type": "string",
                            "description": "Target language code (must have been indexed previously with build_translation_index)"
                        },
                        "include_similar": {
                            "type": "boolean",
                            "description": "Include fuzzy matches when exact translation not found (shows similar terms with similarity scores)",
                            "default": True
                        }
                    },
                    "required": ["terms", "language"]
                }
            ),
            Tool(
                name="get_translation_stats",
                description="Get statistics about indexed translations including language counts and database size. Use to check which languages are available, how many translations are indexed, or to verify translation database status before attempting translations.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "language": {
                            "type": "string",
                            "description": "Optional: Specific language code to get stats for, or omit to get stats for all languages"
                        }
                    }
                }
            ),
            Tool(
                name="generate_pot_template",
                description="Generate a PO/POT template file with translations from indexed language. Creates a ready-to-use translation template with msgid and msgstr pairs. Use when you need to create new translation files, export translations, or prepare translations for distribution.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "terms": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "List of msgid terms to include in the template"
                        },
                        "source_language": {
                            "type": "string",
                            "description": "Source language to extract translations from (e.g., 'ru' for Russian translations)"
                        },
                        "target_language": {
                            "type": "string",
                            "description": "Target language code for the generated PO file (e.g., 'en' for English)"
                        }
                    },
                    "required": ["terms", "source_language", "target_language"]
                }
            ),
            Tool(
                name="add_custom_translation",
                description="Add a custom translation to the translation database. Useful when LLM or user wants to save a preferred translation variant for future use. Custom translations are saved to ChromaDB and will be included in future searches alongside standard translations.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "msgid": {
                            "type": "string",
                            "description": "Original text (source term)"
                        },
                        "msgstr": {
                            "type": "string",
                            "description": "Translated text (your preferred translation)"
                        },
                        "language": {
                            "type": "string",
                            "description": "Target language code (e.g., 'ru', 'fr', 'de')"
                        },
                        "module": {
                            "type": "string",
                            "description": "Optional: Module name for context (default: 'custom')",
                            "default": "custom"
                        },
                        "source": {
                            "type": "string",
                            "description": "Optional: Source of translation (e.g., 'user', 'llm', 'manual')",
                            "default": "llm"
                        },
                        "confidence": {
                            "type": "number",
                            "description": "Optional: Confidence score 0.0-1.0 (default: 1.0)",
                            "default": 1.0,
                            "minimum": 0.0,
                            "maximum": 1.0
                        }
                    },
                    "required": ["msgid", "msgstr", "language"]
                }
            ),
            Tool(
                name="get_custom_translations",
                description="List all custom translations for a specific language. Shows user-added translations that will be used in future searches.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "language": {
                            "type": "string",
                            "description": "Language code to get custom translations for"
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of custom translations to return",
                            "default": 100
                        }
                    },
                    "required": ["language"]
                }
            ),
            Tool(
                name="search_with_custom",
                description="Search for translations including custom ones, with enhanced information about source. Shows whether matches are from standard Odoo translations or custom user/LLM-added translations.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "term": {
                            "type": "string",
                            "description": "Text to search for"
                        },
                        "language": {
                            "type": "string",
                            "description": "Target language code"
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of results",
                            "default": 10
                        },
                        "include_custom": {
                            "type": "boolean",
                            "description": "Include custom translations in results",
                            "default": True
                        }
                    },
                    "required": ["term", "language"]
                }
            )
        ])

    return tools


@server.call_tool()
async def handle_call_tool(name: str, arguments: Dict[str, Any]) -> List[TextContent]:
    """Handle tool calls"""
    global cache_manager, translation_manager

    if name == "get_config":
        info = "Odoo MCP Server Configuration:\n\n"
        info += f"Odoo Path: {config.odoo_path or 'Not configured'}\n"
        info += f"Odoo Core Path: {config.odoo_core_path or 'Not configured'}\n"
        info += f"Cache Directory: {config.cache_dir}\n"
        info += f"Translation Custom Dir: {config.translation_custom_dir or 'Not configured'}\n"
        info += f"\nConfigurable Limits:\n"
        info += f"  Module Limit: {config.default_module_limit}\n"
        info += f"  Search Limit: {config.default_search_limit}\n"
        info += f"  Max Lines: {config.default_max_lines}\n"
        info += f"  Preview Lines: {config.default_preview_lines}\n"
        info += f"  View Limit: {config.default_view_limit}\n"
        info += f"\nAddons Paths ({len(config.addons_paths)}):\n"
        for i, path in enumerate(config.addons_paths, 1):
            info += f"  {i}. {path}\n"

        if config.odoo_core_path and config.odoo_core_path.exists():
            core_files = [f.name for f in config.odoo_core_path.glob("*.py") if f.is_file()]
            info += f"\nCore modules available: {', '.join(core_files[:10])}\n"

        if cache_manager:
            stats = cache_manager.get_stats()
            info += f"\n{'=' * 60}\n"
            info += "Cache Statistics:\n"
            info += f"  Modules indexed: {stats['total_modules']}\n"
            info += f"  Models indexed: {stats['total_models']}\n"
            info += f"  Views indexed: {stats['total_views']}\n"
            info += f"  Files tracked: {stats['cached_files']}\n"
            info += f"  Cache size: {stats['cache_size_mb']:.2f} MB\n"
            info += f"  Last updated: {stats['last_updated'] or 'Never'}\n"

        if translation_manager:
            trans_stats = translation_manager.get_stats()
            if "indexed_languages" in trans_stats:
                info += f"\n{'=' * 60}\n"
                info += "Translation Statistics:\n"
                info += f"  Indexed languages: {', '.join(trans_stats['indexed_languages'])}\n"
                for lang, count in trans_stats.get('total_by_language', {}).items():
                    info += f"    {lang}: {count} translations\n"

        return [TextContent(type="text", text=info)]

    elif name == "rebuild_cache":
        if not cache_manager:
            return [TextContent(type="text", text="Cache manager not initialized")]

        stats = cache_manager.build_index(config.addons_paths)

        result = "Cache rebuilt successfully!\n\n"
        result += f"Indexed:\n"
        result += f"  • {stats['modules']} modules\n"
        result += f"  • {stats['models']} models\n"
        result += f"  • {stats['views']} views\n"
        result += f"  • {stats['files']} files\n"

        return [TextContent(type="text", text=result)]

    elif name == "list_modules":
        if not cache_manager:
            return [TextContent(type="text", text="Cache not initialized. Run rebuild_cache first.")]

        limit = arguments.get("limit", config.default_module_limit)
        modules = list(cache_manager.index["modules"].items())[:limit]

        result = f"Modules ({len(modules)} of {len(cache_manager.index['modules'])}):\n\n"

        for module_name, module_info in modules:
            result += f"• {module_name}\n"
            result += f"  Name: {module_info.get('name', module_name)}\n"
            result += f"  Version: {module_info.get('version', 'N/A')}\n"

            if module_info.get('depends'):
                deps = module_info['depends']
                if len(deps) <= 5:
                    result += f"  Depends: {', '.join(deps)}\n"
                else:
                    result += f"  Depends: {', '.join(deps[:5])} ... ({len(deps)} total)\n"

            result += "\n"

        return [TextContent(type="text", text=result)]

    elif name == "build_translation_index":
        if not polib:
            return [TextContent(type="text", text="polib library not installed. Please install it: pip install polib")]

        if not translation_manager:
            return [TextContent(type="text", text="Translation manager not initialized")]

        language = arguments["language"]
        custom_dir = arguments.get("custom_dir")
        if not custom_dir:
            custom_dir = config.translation_custom_dir

        # Convert custom_dir string to Path if provided
        custom_dir_path = None
        if custom_dir:
            custom_dir_path = Path(custom_dir)
            if not custom_dir_path.exists():
                return [TextContent(type="text", text=f"Custom directory not found: {custom_dir}")]

        stats = translation_manager.build_translation_index(config.addons_paths, language, custom_dir_path)

        if "error" in stats:
            return [TextContent(type="text", text=f"Error: {stats['error']}")]

        result = f"Translation index built for language: {language}\n\n"
        if custom_dir_path:
            result += f"Custom directory processed: {custom_dir_path}\n\n"
        result += f"Statistics:\n"
        result += f"  • PO files processed: {stats['po_files']}\n"
        result += f"  • Total entries: {stats['entries']}\n"
        result += f"  • Translated entries: {stats['translated']}\n"

        return [TextContent(type="text", text=result)]

    elif name == "translate_terms":
        if not polib:
            return [TextContent(type="text", text="polib library not installed")]

        if not translation_manager:
            return [TextContent(type="text", text="Translation manager not initialized")]

        terms = arguments["terms"]
        language = arguments["language"]
        include_similar = arguments.get("include_similar", True)

        if language not in translation_manager.get_available_languages():
            return [
                TextContent(type="text", text=f"Language '{language}' not indexed. Run build_translation_index first.")]

        results = translation_manager.translate_terms(terms, language)

        output = f"Translation Results for {language}:\n"
        output += "=" * 60 + "\n\n"

        for item in results:
            output += f"Term: {item['msgid']}\n"

            if item['status'] == 'exact':
                output += f"✓ Translation: {item['msgstr']}\n"
            elif item['status'] == 'similar' and include_similar:
                output += f"⚠ No exact match found\n"
                if item.get('suggestions'):
                    output += f"  Similar translations:\n"
                    for sug in item['suggestions']:
                        output += f"    • {sug['msgid']} → {sug['msgstr']} (score: {sug['score']})\n"
            else:
                output += f"✗ No translation found\n"

            output += "\n"

        return [TextContent(type="text", text=output)]

    elif name == "get_translation_stats":
        if not translation_manager:
            return [TextContent(type="text", text="Translation manager not initialized")]

        language = arguments.get("language")
        stats = translation_manager.get_stats(language)

        if "error" in stats:
            return [TextContent(type="text", text=f"Error: {stats['error']}")]

        result = "Translation Statistics:\n"
        result += "=" * 60 + "\n\n"

        if language:
            result += f"Language: {stats['language']}\n"
            result += f"Total translations: {stats['total_translations']}\n"
            result += f"Indexed words: {stats['indexed_words']}\n"
        else:
            result += f"Indexed languages: {', '.join(stats['indexed_languages'])}\n\n"
            for lang, count in stats['total_by_language'].items():
                result += f"  {lang}: {count} translations\n"

        return [TextContent(type="text", text=result)]

    elif name == "generate_pot_template":
        if not polib:
            return [TextContent(type="text", text="polib library not installed")]

        if not translation_manager:
            return [TextContent(type="text", text="Translation manager not initialized")]

        terms = arguments["terms"]
        source_lang = arguments["source_language"]
        target_lang = arguments["target_language"]

        if source_lang not in translation_manager.get_available_languages():
            return [TextContent(type="text", text=f"Source language '{source_lang}' not indexed")]

        results = translation_manager.translate_terms(terms, source_lang)

        # Generate POT template
        po = polib.POFile()
        po.metadata = {
            'Project-Id-Version': '1.0',
            'Report-Msgid-Bugs-To': '',
            'POT-Creation-Date': datetime.now().strftime('%Y-%m-%d %H:%M%z'),
            'PO-Revision-Date': datetime.now().strftime('%Y-%m-%d %H:%M%z'),
            'Language': target_lang,
            'Content-Type': 'text/plain; charset=UTF-8',
        }

        for item in results:
            entry = polib.POEntry(
                msgid=item['msgid'],
                msgstr=item.get('msgstr', ''),
            )
            po.append(entry)

        pot_content = str(po)

        result = f"Generated PO template for {target_lang} using {source_lang} translations:\n"
        result += "=" * 60 + "\n\n"
        result += pot_content

        return [TextContent(type="text", text=result)]

    elif name == "add_custom_translation":
        if not polib:
            return [TextContent(type="text", text="polib library not installed")]

        if not translation_manager:
            return [TextContent(type="text", text="Translation manager not initialized")]

        msgid = arguments["msgid"]
        msgstr = arguments["msgstr"]
        language = arguments["language"]
        module = arguments.get("module", "custom")
        source = arguments.get("source", "llm")
        confidence = arguments.get("confidence", 1.0)

        result = translation_manager.add_custom_translation(
            msgid, msgstr, language, module, source, confidence
        )

        if "error" in result:
            return [TextContent(type="text", text=f"Error: {result['error']}")]

        output = f"✅ Custom translation added successfully!\n\n"
        output += f"Original: {result['msgid']}\n"
        output += f"Translation: {result['msgstr']}\n"
        output += f"Language: {result['language']}\n"
        output += f"Module: {result['module']}\n"
        output += f"Source: {result['source']}\n"
        output += f"Confidence: {result['confidence']}\n"
        output += f"Entry ID: {result['id']}\n\n"
        output += "This translation will be used in future searches."

        return [TextContent(type="text", text=output)]

    elif name == "get_custom_translations":
        if not polib:
            return [TextContent(type="text", text="polib library not installed")]

        if not translation_manager:
            return [TextContent(type="text", text="Translation manager not initialized")]

        language = arguments["language"]
        limit = arguments.get("limit", 100)

        translations = translation_manager.get_custom_translations(language, limit)

        if not translations:
            return [TextContent(type="text", text=f"No custom translations found for language '{language}'")]

        output = f"Custom Translations for {language} ({len(translations)} found):\n"
        output += "=" * 80 + "\n\n"

        for i, trans in enumerate(translations, 1):
            output += f"{i}. Entry ID: {trans['id']}\n"
            output += f"   Source: {trans['source']}\n"
            output += f"   Original: {trans['msgid']}\n"
            output += f"   Translation: {trans['msgstr']}\n"
            output += f"   Module: {trans['module']}\n"
            output += f"   Confidence: {trans['confidence']}\n"
            output += f"   Added: {trans.get('added_at', 'unknown')}\n\n"

        return [TextContent(type="text", text=output)]

    elif name == "delete_custom_translation":
        if not polib:
            return [TextContent(type="text", text="polib library not installed")]

        if not translation_manager:
            return [TextContent(type="text", text="Translation manager not initialized")]

        entry_id = arguments["entry_id"]
        language = arguments["language"]

        result = translation_manager.delete_custom_translation(entry_id, language)

        if "error" in result:
            return [TextContent(type="text", text=f"Error: {result['error']}")]

        return [TextContent(type="text", text=f"✅ Custom translation deleted successfully: {entry_id}")]

    elif name == "search_with_custom":
        if not polib:
            return [TextContent(type="text", text="polib library not installed")]

        if not translation_manager:
            return [TextContent(type="text", text="Translation manager not initialized")]

        term = arguments["term"]
        language = arguments["language"]
        limit = arguments.get("limit", 10)
        include_custom = arguments.get("include_custom", True)

        # Use the existing translate_term method which already includes custom translations
        # (they're stored in the same ChromaDB collection)
        results = translation_manager.translate_term(term, language, limit * 2)

        if not results:
            return [TextContent(type="text", text=f"No translations found for '{term}' in {language}")]

        # Filter results if needed
        if not include_custom:
            results = [r for r in results if r.get('module') != 'custom']

        output = f"Search results for '{term}' in {language}:\n"
        output += "=" * 80 + "\n\n"

        for i, result in enumerate(results[:limit], 1):
            source_type = "🔄 CUSTOM" if result.get('module') == 'custom' else "📦 ODOO"

            output += f"{i}. {source_type}\n"
            output += f"   Match: {result['msgid']}\n"
            output += f"   Translation: {result['msgstr']}\n"
            output += f"   Module: {result['module']}\n"
            output += f"   Score: {result['score']}\n"
            output += f"   Type: {result['match_type']}\n\n"

        # Check if custom translations exist for this term
        all_custom = translation_manager.get_custom_translations(language, 100)
        term_custom = [t for t in all_custom if term.lower() in t['msgid'].lower()]

        if term_custom:
            output += f"\n💡 Found {len(term_custom)} custom translation(s) related to this term:\n"
            for custom in term_custom[:3]:
                output += f"   • {custom['msgid']} → {custom['msgstr']} (source: {custom['source']})\n"

        return [TextContent(type="text", text=output)]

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

    elif name == "get_module_summary":
        if not cache_manager:
            return [TextContent(type="text", text="Cache not initialized. Run rebuild_cache first.")]

        module_name = arguments["module_name"]

        if module_name not in cache_manager.index["modules"]:
            return [TextContent(type="text", text=f"Module '{module_name}' not found")]

        module_info = cache_manager.index["modules"][module_name]

        result = f"Module: {module_name}\n"
        result += "=" * 60 + "\n\n"
        result += f"Name: {module_info.get('name', module_name)}\n"
        result += f"Version: {module_info.get('version', 'N/A')}\n"
        result += f"Path: {module_info['path']}\n\n"

        if module_info.get('depends'):
            result += f"Dependencies ({len(module_info['depends'])}):\n"
            result += "  " + ", ".join(module_info['depends']) + "\n\n"

        models = cache_manager.get_module_models(module_name)

        if models:
            result += f"Models ({len(models)}):\n"
            result += "-" * 60 + "\n"
            for model in models:
                result += f"  • {model}\n"

        views = [
            view_id for view_id, view_info in cache_manager.index["views"].items()
            if view_info["module"] == module_name
        ]

        if views:
            result += f"\nViews ({len(views)}):\n"
            result += "-" * 60 + "\n"
            for view_id in views[:config.default_view_limit]:
                result += f"  • {view_id}\n"
            if len(views) > config.default_view_limit:
                result += f"  ... and {len(views) - config.default_view_limit} more\n"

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

        models_dir = module_path / "models"
        if models_dir.exists():
            for py_file in models_dir.glob("*.py"):
                if py_file.name != "__init__.py":
                    models.extend(parse_python_file(py_file))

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
                result += f"\nMethods: {', '.join(model['methods'])}\n"

            result += "\n" + "-" * 60 + "\n\n"

        return [TextContent(type="text", text=result)]

    elif name == "get_module_views":
        module_name = arguments["module_name"]
        limit = arguments.get("limit", config.default_view_limit)
        module_path = find_module_path(module_name)

        if not module_path:
            return [TextContent(
                type="text",
                text=f"Module '{module_name}' not found"
            )]

        views = []

        views_dir = module_path / "views"
        if views_dir.exists():
            for xml_file in views_dir.glob("*.xml"):
                views.extend(parse_xml_views(xml_file))

        data_dir = module_path / "data"
        if data_dir.exists():
            for xml_file in data_dir.glob("*.xml"):
                views.extend(parse_xml_views(xml_file))

        for xml_file in module_path.glob("*.xml"):
            views.extend(parse_xml_views(xml_file))

        if not views:
            return [TextContent(
                type="text",
                text=f"No views found in module '{module_name}'"
            )]

        result = f"Views in module '{module_name}' (showing {min(limit, len(views))} of {len(views)}):\n\n"
        for view in views[:limit]:
            if "error" in view:
                result += f"Error in {view.get('file', 'unknown')}: {view['error']}\n\n"
                continue

            result += f"ID: {view['id']}\n"
            result += f"Model: {view['model']}\n"
            result += f"File: {view['file']}\n"

            if view['fields']:
                result += "Fields:\n"
                for key, value in list(view['fields'].items())[:5]:
                    result += f"  {key}: {value[:100]}\n"

            result += "\n" + "-" * 60 + "\n\n"

        return [TextContent(type="text", text=result)]

    elif name == "search_models":
        if not cache_manager:
            return [TextContent(type="text", text="Cache not initialized. Run rebuild_cache first.")]

        query = arguments["query"]
        limit = arguments.get("limit", config.default_search_limit)

        results = cache_manager.search_models(query)[:limit]

        if not results:
            return [TextContent(type="text", text=f"No models found matching '{query}'")]

        result = f"Found {len(results)} model(s) matching '{query}':\n\n"

        for item in results:
            result += f"• {item['model_name']}\n"
            result += f"  Module: {item['module']}\n"
            result += f"  File: {item['file']}\n"
            result += f"  Class: {item['class_name']}\n"
            if item.get('inherits'):
                result += f"  Inherits: {', '.join(item['inherits'])}\n"
            result += "\n"

        return [TextContent(type="text", text=result)]

    elif name == "get_model_details":
        if not cache_manager:
            return [TextContent(type="text", text="Cache not initialized. Run rebuild_cache first.")]

        model_name = arguments["model_name"]

        model_details = cache_manager.get_cached_model_details(model_name)

        if not model_details:
            return [TextContent(type="text", text=f"Model '{model_name}' not found")]

        result = f"Model: {model_name}\n"
        result += "=" * 60 + "\n\n"

        result += f"Class: {model_details.get('name', 'N/A')}\n"
        result += f"Technical Name: {model_details.get('technical_name', 'N/A')}\n"

        if model_details.get('description'):
            result += f"Description: {model_details['description']}\n"

        if model_details.get('inherits'):
            result += f"Inherits: {', '.join(model_details['inherits'])}\n"

        result += f"File: {model_details.get('file', 'N/A')}\n\n"

        if model_details.get('fields'):
            result += f"FIELDS ({len(model_details['fields'])}):\n"
            result += "-" * 60 + "\n\n"

            for field in model_details['fields']:
                result += f"  {field['name']} ({field['type']})\n"

                if field.get('parameters'):
                    for key, value in field['parameters'].items():
                        result += f"    • {key}: {value}\n"
                result += "\n"

        if model_details.get('methods'):
            result += f"\nMETHODS ({len(model_details['methods'])}):\n"
            result += "-" * 60 + "\n"
            result += "  " + ", ".join(model_details['methods']) + "\n"

        return [TextContent(type="text", text=result)]

    elif name == "get_model_views":
        model_name = arguments["model_name"]
        limit = arguments.get("limit", config.default_view_limit)

        views = []

        for addons_path in config.addons_paths:
            for module_path in addons_path.iterdir():
                if not module_path.is_dir():
                    continue

                views_dir = module_path / "views"
                data_dir = module_path / "data"
                search_dirs = []

                if views_dir.exists():
                    search_dirs.append(views_dir)
                if data_dir.exists():
                    search_dirs.append(data_dir)
                search_dirs.append(module_path)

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

        result = f"Views for model '{model_name}' (showing {min(limit, len(views))} of {len(views)}):\n\n"

        for view in views[:limit]:
            result += f"Module: {view['module']}\n"
            result += f"ID: {view['id']}\n"
            result += f"File: {view['file']}\n"

            if view['fields']:
                result += "Fields:\n"
                for key, value in list(view['fields'].items())[:3]:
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

        max_lines = arguments.get("max_lines", config.default_preview_lines)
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
            if cls['methods']:
                result += f"    Methods: {', '.join(cls['methods'][:10])}\n"

        result += f"\nTop-level Functions ({len(file_info['functions'])}):\n"
        result += "  " + ", ".join(file_info['functions'][:20]) + "\n"

        result += f"\nImports ({len(file_info['imports'])}):\n"
        for imp in file_info['imports'][:10]:
            result += f"  {imp}\n"

        result += f"\n{'=' * 60}\n"
        result += f"File Preview (first {max_lines} lines):\n"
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

        max_lines = arguments.get("max_lines", config.default_preview_lines)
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
            if cls['methods']:
                result += f"    Key methods: {', '.join(cls['methods'][:10])}\n"

        result += f"\nTop-level Functions ({len(file_info['functions'])}):\n"
        result += "  " + ", ".join(file_info['functions'][:20]) + "\n"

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

        max_lines = arguments.get("max_lines", config.default_preview_lines)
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
            if cls['methods']:
                result += f"    Methods: {', '.join(cls['methods'][:10])}\n"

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
        max_lines = arguments.get("max_lines", config.default_max_lines)

        file_path = Path(file_path_str)

        if not file_path.is_absolute():
            if config.odoo_path:
                file_path = config.odoo_path / file_path_str

            if not file_path.exists() and config.odoo_core_path:
                file_path = config.odoo_core_path / file_path_str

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
    global cache_manager, translation_manager

    parse_args()

    # Initialize cache manager
    if config.cache_dir:
        cache_manager = CacheManager(config.cache_dir)
        translation_manager = TranslationManager(config.cache_dir)

        if cache_manager.needs_rebuild():
            print("Cache needs rebuild, building index...", file=sys.stderr)
            cache_manager.build_index(config.addons_paths)
        else:
            print("Using existing cache index", file=sys.stderr)

    print(f"Odoo MCP Server Starting...", file=sys.stderr)
    print(f"Odoo Path: {config.odoo_path}", file=sys.stderr)
    print(f"Core Path: {config.odoo_core_path}", file=sys.stderr)
    print(f"Addons Paths: {len(config.addons_paths)}", file=sys.stderr)
    print(f"Cache Directory: {config.cache_dir}", file=sys.stderr)
    print(
        f"Configured Limits: modules={config.default_module_limit}, search={config.default_search_limit}, lines={config.default_max_lines}",
        file=sys.stderr)

    if cache_manager:
        stats = cache_manager.get_stats()
        print(f"Cache Stats: {stats['total_modules']} modules, {stats['total_models']} models",
              file=sys.stderr)

    if polib:
        print("Translation support: ENABLED", file=sys.stderr)
    else:
        print("Translation support: DISABLED (install polib to enable)", file=sys.stderr)

    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name="odoo-mcp-server",
                server_version="2.1.0",
                capabilities=server.get_capabilities(
                    notification_options=NotificationOptions(),
                    experimental_capabilities={},
                )
            )
        )


if __name__ == "__main__":
    asyncio.run(main())
