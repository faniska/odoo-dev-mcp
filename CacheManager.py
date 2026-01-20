import sys
import ast
import hashlib
import json
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional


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