#!/usr/bin/env python3
"""
Translation Manager using ChromaDB for semantic vector search
Handles multiple translations per term with module context
Optimized for memory efficiency and stability

Recommended Models (in order of preference):
1. sentence-transformers/LaBSE (default)
   - Best for cross-lingual matching (768 dims)
   - Trained on 109 languages
   - Good for matching English↔Russian, etc.

2. sentence-transformers/paraphrase-multilingual-mpnet-base-v2
   - Better semantic understanding (768 dims)
   - 50+ languages
   - Good balance of quality and speed

3. intfloat/multilingual-e5-large
   - Highest quality (1024 dims)
   - Best semantic matching
   - Slower, more memory

4. paraphrase-multilingual-MiniLM-L12-v2
   - Fastest, smallest (384 dims)
   - Lower quality but good for large datasets
   - Use only if memory is critical
"""

import json
import logging
import gc
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional, Generator
from collections import defaultdict
from dataclasses import dataclass
import hashlib

try:
    import polib
except ImportError:
    polib = None

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

try:
    import chromadb
    from chromadb.config import Settings
    from sentence_transformers import SentenceTransformer

    CHROMA_AVAILABLE = True
except ImportError:
    CHROMA_AVAILABLE = False
    logger.warning(
        "chromadb or sentence-transformers not installed. "
        "Install with: pip install chromadb sentence-transformers"
    )


@dataclass
class BatchConfig:
    """Configuration for batch processing"""
    embedding_batch_size: int = 64  # Small batch for memory efficiency
    po_batch_size: int = 500  # Process PO entries in batches
    max_msgid_length: int = 1000  # Skip very long msgids
    save_interval: int = 1000  # Save to ChromaDB every N entries


class ChromaTranslationManager:
    """
    Translation manager using ChromaDB for vector search
    Supports multiple translations per msgid with module context
    """

    def __init__(
            self,
            cache_dir: Path,
            model_name: str = "sentence-transformers/LaBSE"
    ):
        """
        Initialize ChromaDB translation manager

        Args:
            cache_dir: Directory for storing ChromaDB and cache files
            model_name: Sentence transformer model to use
        """
        self.cache_dir = cache_dir
        self.chroma_dir = cache_dir / "chromadb"
        self.metadata_file = cache_dir / "translation_metadata.json"

        # Batch processing configuration
        self.batch_config = BatchConfig()

        # Initialize sentence transformer model (lazy loaded)
        self.model = None
        self.model_name = model_name
        self.model_loaded = False

        # ChromaDB client and collections
        self.chroma_client = None
        self.collections: Dict[str, Any] = {}  # {language: collection}

        # Metadata for tracking indexed modules
        self.metadata: Dict[str, Any] = {
            "languages": {},  # {lang: {modules: [list], entry_count: int}}
            "model_name": model_name
        }

        self._ensure_structure()
        self._load_metadata()

        if CHROMA_AVAILABLE:
            self._initialize_chromadb()

    def _ensure_structure(self):
        """Create cache structure"""
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self.chroma_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.error(f"Failed to create cache structure: {e}")

    def _load_metadata(self):
        """Load metadata from disk"""
        if self.metadata_file.exists():
            try:
                with open(self.metadata_file, 'r', encoding='utf-8') as f:
                    self.metadata = json.load(f)
                logger.info(f"Loaded metadata: {len(self.metadata.get('languages', {}))} languages")
            except Exception as e:
                logger.error(f"Could not load metadata: {e}")

    def _save_metadata(self):
        """Save metadata to disk"""
        try:
            with open(self.metadata_file, 'w', encoding='utf-8') as f:
                json.dump(self.metadata, f, indent=2, ensure_ascii=False)
            logger.debug("Metadata saved")
        except Exception as e:
            logger.error(f"Could not save metadata: {e}")

    def _initialize_chromadb(self):
        """Initialize ChromaDB client"""
        try:
            self.chroma_client = chromadb.PersistentClient(
                path=str(self.chroma_dir),
                settings=Settings(
                    anonymized_telemetry=False,
                    allow_reset=True
                )
            )
            logger.info("ChromaDB initialized")
        except Exception as e:
            logger.error(f"Failed to initialize ChromaDB: {e}")
            self.chroma_client = None

    def _get_or_create_collection(self, language: str):
        """Get or create ChromaDB collection for language"""
        if not self.chroma_client:
            return None

        collection_name = f"translations_{language}"

        if language in self.collections:
            return self.collections[language]

        try:
            # Try to get existing collection
            collection = self.chroma_client.get_or_create_collection(
                name=collection_name,
                metadata={"language": language}
            )
            self.collections[language] = collection
            logger.info(f"Collection '{collection_name}' ready (count: {collection.count()})")
            return collection
        except Exception as e:
            logger.error(f"Failed to get/create collection for {language}: {e}")
            return None

    def _initialize_model(self) -> bool:
        """Lazy load the sentence transformer model"""
        if not CHROMA_AVAILABLE:
            logger.warning("ChromaDB dependencies not available")
            return False

        if self.model is None:
            try:
                logger.info(f"Loading sentence transformer model: {self.model_name}...")

                self.model = SentenceTransformer(
                    self.model_name,
                    device='cpu',
                    cache_folder=str(self.cache_dir / "model_cache")
                )

                self.model_loaded = True
                logger.info("Model loaded successfully")
                return True
            except Exception as e:
                logger.error(f"Failed to load model: {e}")
                self.model = None
                self.model_loaded = False
                return False
        return True

    def _generate_entry_id(self, msgid: str, module: str, language: str) -> str:
        """Generate unique ID for translation entry"""
        # Create hash to ensure uniqueness while keeping it readable
        content = f"{language}:{module}:{msgid}"
        hash_suffix = hashlib.md5(content.encode()).hexdigest()[:8]
        return f"{language}_{module}_{hash_suffix}"

    def _process_po_file_batched(
            self,
            po_file: Path,
            language: str,
            module: str
    ) -> Generator[List[Dict[str, Any]], None, int]:
        """Process PO file in batches"""
        if not polib:
            yield []
            return 0

        try:
            po = polib.pofile(str(po_file))
            batch = []
            total_processed = 0

            for entry in po:
                if not entry.msgid or not entry.msgstr:
                    continue

                msgid = entry.msgid.strip()
                msgstr = entry.msgstr.strip()

                # Skip empty or too long entries
                if not msgstr or len(msgid) > self.batch_config.max_msgid_length:
                    continue

                # Create entry with context
                entry_data = {
                    "msgid": msgid,
                    "msgstr": msgstr,
                    "module": module,
                    "language": language,
                    "file": str(po_file.name)
                }

                batch.append(entry_data)
                total_processed += 1

                # Yield batch when full
                if len(batch) >= self.batch_config.po_batch_size:
                    yield batch
                    batch = []
                    gc.collect()  # Clear memory

            # Yield remaining entries
            if batch:
                yield batch

            return total_processed

        except Exception as e:
            logger.error(f"Error processing {po_file}: {e}")
            return 0

    def _add_entries_to_chroma(
            self,
            entries: List[Dict[str, Any]],
            collection,
            language: str
    ) -> int:
        """Add translation entries to ChromaDB collection"""
        if not entries or not collection or not self.model:
            return 0

        try:
            # Extract msgids for embedding
            msgids = [e["msgid"] for e in entries]

            # Generate embeddings in sub-batches
            all_embeddings = []
            batch_size = self.batch_config.embedding_batch_size

            for i in range(0, len(msgids), batch_size):
                sub_batch = msgids[i:i + batch_size]
                embeddings = self.model.encode(
                    sub_batch,
                    show_progress_bar=False,
                    normalize_embeddings=True,
                    batch_size=16,
                    convert_to_numpy=True
                )
                all_embeddings.extend(embeddings.tolist())

                # Clear memory after each sub-batch
                del embeddings
                gc.collect()

            # Prepare data for ChromaDB
            ids = []
            documents = []
            metadatas = []

            for entry in entries:
                entry_id = self._generate_entry_id(
                    entry["msgid"],
                    entry["module"],
                    language
                )

                ids.append(entry_id)
                # Document is the msgid (what we search for)
                documents.append(entry["msgid"])
                # Metadata contains the translation and context
                metadatas.append({
                    "msgstr": entry["msgstr"],
                    "module": entry["module"],
                    "language": language,
                    "file": entry.get("file", "")
                })

            # Add to collection
            collection.add(
                ids=ids,
                embeddings=all_embeddings,
                documents=documents,
                metadatas=metadatas
            )

            # Clear memory
            del all_embeddings
            gc.collect()

            return len(entries)

        except Exception as e:
            logger.error(f"Error adding entries to ChromaDB: {e}")
            return 0

    def build_translation_index(
            self,
            addons_paths: List[Path],
            language: str,
            custom_dir: Optional[Path] = None
    ) -> Dict[str, Any]:
        """
        Build translation index from PO files

        Args:
            addons_paths: List of Odoo addons paths
            language: Language code (e.g., 'ru', 'fr')
            custom_dir: Optional custom directory with PO files
        """
        if not polib:
            return {"error": "polib not installed"}

        if not CHROMA_AVAILABLE:
            return {
                "error": "ChromaDB not installed. Install: pip install chromadb sentence-transformers"
            }

        if not self._initialize_model():
            return {"error": "Failed to initialize sentence transformer model"}

        logger.info(f"Building translation index for language: {language}")

        # Get or create collection
        collection = self._get_or_create_collection(language)
        if not collection:
            return {"error": "Failed to create ChromaDB collection"}

        stats = {
            "po_files": 0,
            "entries_processed": 0,
            "entries_indexed": 0,
            "modules": set(),
            "batches": 0
        }

        try:
            # Initialize language metadata
            if language not in self.metadata["languages"]:
                self.metadata["languages"][language] = {
                    "modules": [],
                    "entry_count": 0
                }

            # Process custom directory
            if custom_dir and custom_dir.exists():
                logger.info(f"Processing custom directory: {custom_dir}")
                for po_file in custom_dir.glob("*.po"):
                    stats["po_files"] += 1
                    module = po_file.stem
                    stats["po_files"] += 1
                    stats["modules"].add(module)
                    print(f"Processing {po_file}", file=sys.stderr)
                    for batch in self._process_po_file_batched(po_file, language, module):
                        if batch:
                            indexed = self._add_entries_to_chroma(batch, collection, language)
                            stats["entries_indexed"] += indexed
                            stats["entries_processed"] += len(batch)
                            stats["batches"] += 1

                            if stats["batches"] % 10 == 0:
                                logger.info(
                                    f"Processed {stats['batches']} batches, "
                                    f"{stats['entries_indexed']} entries indexed"
                                )

            # Process addons paths
            for addons_path in addons_paths:
                if not addons_path.exists():
                    continue

                for module_dir in addons_path.iterdir():
                    if not module_dir.is_dir():
                        continue

                    i18n_dir = module_dir / "i18n"
                    if not i18n_dir.exists():
                        continue

                    po_file = i18n_dir / f"{language}.po"
                    if not po_file.exists():
                        continue

                    module = module_dir.name
                    stats["po_files"] += 1
                    stats["modules"].add(module)
                    print(f"Processing {po_file}", file=sys.stderr)
                    for batch in self._process_po_file_batched(po_file, language, module):
                        if batch:
                            indexed = self._add_entries_to_chroma(batch, collection, language)
                            stats["entries_indexed"] += indexed
                            stats["entries_processed"] += len(batch)
                            stats["batches"] += 1

                            if stats["batches"] % 10 == 0:
                                logger.info(
                                    f"Processed {stats['batches']} batches, "
                                    f"{stats['entries_indexed']} entries indexed"
                                )
                                gc.collect()

            # Update metadata
            self.metadata["languages"][language]["modules"] = list(stats["modules"])
            self.metadata["languages"][language]["entry_count"] = stats["entries_indexed"]
            self._save_metadata()

            logger.info(
                f"Translation index built: {stats['po_files']} files, "
                f"{stats['entries_indexed']} entries from {len(stats['modules'])} modules"
            )

            return {
                "po_files": stats["po_files"],
                "entries_processed": stats["entries_processed"],
                "entries_indexed": stats["entries_indexed"],
                "modules": list(stats["modules"]),
                "batches": stats["batches"]
            }

        except Exception as e:
            logger.error(f"Error building translation index: {e}")
            return {"error": str(e)}

    def translate_term(
            self,
            msgid: str,
            language: str,
            limit: int = 5,
            module_filter: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Translate a single term with semantic search

        Args:
            msgid: Text to translate
            language: Target language
            limit: Maximum number of results
            module_filter: Optional module name to filter results
        """
        if not msgid or not msgid.strip():
            return []

        collection = self._get_or_create_collection(language)
        if not collection or not self._initialize_model():
            return []

        try:
            msgid = msgid.strip()

            # Generate embedding
            embedding = self.model.encode(
                [msgid],
                normalize_embeddings=True,
                show_progress_bar=False
            )

            # Search in ChromaDB
            results = collection.query(
                query_embeddings=embedding.tolist(),
                n_results=limit * 3,  # Get more to allow filtering
                include=["documents", "metadatas", "distances"]
            )

            # Process results
            translations = []
            seen = set()

            if results and results['ids'] and results['ids'][0]:
                for i, doc_id in enumerate(results['ids'][0]):
                    metadata = results['metadatas'][0][i]
                    distance = results['distances'][0][i]

                    # Convert distance to similarity (0-1)
                    similarity = 1 / (1 + distance)

                    # Apply module filter if specified
                    if module_filter and metadata.get('module') != module_filter:
                        continue

                    msgstr = metadata.get('msgstr', '')
                    module = metadata.get('module', '')

                    # Create unique key to avoid duplicates
                    key = f"{msgstr}:{module}"
                    if key in seen:
                        continue
                    seen.add(key)

                    translations.append({
                        "msgid": results['documents'][0][i],
                        "msgstr": msgstr,
                        "module": module,
                        "score": round(similarity, 3),
                        "match_type": "exact" if similarity > 0.99 else "semantic"
                    })

                    if len(translations) >= limit:
                        break

            return translations

        except Exception as e:
            logger.error(f"Error translating term: {e}")
            return []

    def translate_terms(
            self,
            terms: List[str],
            language: str,
            similarity_threshold: float = 0.5,
            module_filter: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Translate multiple terms"""
        results = []

        for term in terms:
            if not term or not term.strip():
                results.append({
                    "msgid": term,
                    "msgstr": None,
                    "status": "empty"
                })
                continue

            translations = self.translate_term(
                term,
                language,
                limit=3,
                module_filter=module_filter
            )

            if translations:
                # Check if we have an exact or high-confidence match
                best = translations[0]
                if best['score'] >= 0.95:
                    results.append({
                        "msgid": term,
                        "msgstr": best['msgstr'],
                        "module": best['module'],
                        "status": "exact",
                        "score": best['score']
                    })
                else:
                    # Return suggestions
                    filtered = [
                        t for t in translations
                        if t['score'] >= similarity_threshold
                    ]
                    results.append({
                        "msgid": term,
                        "msgstr": None,
                        "status": "similar",
                        "suggestions": filtered
                    })
            else:
                results.append({
                    "msgid": term,
                    "msgstr": None,
                    "status": "not_found"
                })

        return results

    def get_stats(self, language: Optional[str] = None) -> Dict[str, Any]:
        """Get translation statistics"""
        if language:
            collection = self._get_or_create_collection(language)
            if not collection:
                return {"error": f"Language {language} not indexed"}

            lang_meta = self.metadata.get("languages", {}).get(language, {})

            return {
                "language": language,
                "entry_count": collection.count(),
                "modules": lang_meta.get("modules", []),
                "module_count": len(lang_meta.get("modules", [])),
                "model": self.model_name,
                "model_loaded": self.model_loaded
            }
        else:
            languages = self.metadata.get("languages", {})
            return {
                "indexed_languages": list(languages.keys()),
                "total_by_language": {
                    lang: {
                        "entries": info.get("entry_count", 0),
                        "modules": len(info.get("modules", []))
                    }
                    for lang, info in languages.items()
                },
                "model": self.model_name,
                "model_loaded": self.model_loaded,
                "chroma_available": CHROMA_AVAILABLE
            }

    def get_available_languages(self) -> List[str]:
        """Get list of indexed languages"""
        return list(self.metadata.get("languages", {}).keys())

    def clear_cache(self, language: Optional[str] = None):
        """Clear cache for a language or all languages"""
        try:
            if not self.chroma_client:
                return {"error": "ChromaDB not initialized"}

            if language:
                collection_name = f"translations_{language}"
                try:
                    self.chroma_client.delete_collection(collection_name)
                    if language in self.collections:
                        del self.collections[language]
                    if language in self.metadata.get("languages", {}):
                        del self.metadata["languages"][language]
                    self._save_metadata()
                    logger.info(f"Cleared cache for language: {language}")
                except Exception as e:
                    logger.warning(f"Could not delete collection {collection_name}: {e}")
            else:
                # Clear all collections
                for lang in list(self.metadata.get("languages", {}).keys()):
                    collection_name = f"translations_{lang}"
                    try:
                        self.chroma_client.delete_collection(collection_name)
                    except Exception as e:
                        logger.warning(f"Could not delete collection {collection_name}: {e}")

                self.collections.clear()
                self.metadata["languages"] = {}
                self._save_metadata()
                logger.info("Cleared all translation cache")

            return {"success": True}
        except Exception as e:
            logger.error(f"Failed to clear cache: {e}")
            return {"error": str(e)}

    # Add this method to the ChromaTranslationManager class
    def add_custom_translation(
            self,
            msgid: str,
            msgstr: str,
            language: str,
            module: str = "custom",
            source: str = "user",
            confidence: float = 1.0
    ) -> Dict[str, Any]:
        """
        Add a custom translation to ChromaDB

        Args:
            msgid: Original text
            msgstr: Translated text
            language: Language code
            module: Module name (default: 'custom')
            source: Source of translation (e.g., 'user', 'llm')
            confidence: Confidence score (0.0 to 1.0)
        """
        if not self._initialize_model():
            return {"error": "Model not initialized"}

        if not msgid or not msgstr:
            return {"error": "msgid and msgstr are required"}

        collection = self._get_or_create_collection(language)
        if not collection:
            return {"error": f"Failed to get collection for {language}"}

        try:
            # Generate embedding for the msgid
            embedding = self.model.encode(
                [msgid],
                normalize_embeddings=True,
                show_progress_bar=False
            )

            # Generate unique ID
            entry_id = self._generate_entry_id(msgid, module, language)

            # Add to collection
            collection.add(
                ids=[entry_id],
                embeddings=embedding.tolist(),
                documents=[msgid],
                metadatas=[{
                    "msgstr": msgstr,
                    "module": module,
                    "language": language,
                    "source": source,
                    "confidence": confidence,
                    "custom": True,
                    "added_at": datetime.now().isoformat()
                }]
            )

            # Update metadata
            if language not in self.metadata["languages"]:
                self.metadata["languages"][language] = {
                    "modules": [module],
                    "entry_count": 1,
                    "custom_count": 1
                }
            else:
                lang_meta = self.metadata["languages"][language]
                if module not in lang_meta["modules"]:
                    lang_meta["modules"].append(module)
                lang_meta["entry_count"] = collection.count()
                lang_meta["custom_count"] = lang_meta.get("custom_count", 0) + 1

            self._save_metadata()

            return {
                "success": True,
                "id": entry_id,
                "msgid": msgid,
                "msgstr": msgstr,
                "language": language,
                "module": module,
                "source": source,
                "confidence": confidence
            }

        except Exception as e:
            logger.error(f"Error adding custom translation: {e}")
            return {"error": str(e)}

    def delete_custom_translation(
            self,
            entry_id: str,
            language: str
    ) -> Dict[str, Any]:
        """
        Delete a custom translation
        """
        collection = self._get_or_create_collection(language)
        if not collection:
            return {"error": f"Failed to get collection for {language}"}

        try:
            collection.delete(ids=[entry_id])

            # Update metadata
            if language in self.metadata["languages"]:
                lang_meta = self.metadata["languages"][language]
                lang_meta["entry_count"] = collection.count()
                lang_meta["custom_count"] = max(0, lang_meta.get("custom_count", 0) - 1)
                self._save_metadata()

            return {"success": True, "deleted_id": entry_id}

        except Exception as e:
            logger.error(f"Error deleting custom translation: {e}")
            return {"error": str(e)}

    def get_custom_translations(
            self,
            language: str,
            limit: int = 100
    ) -> List[Dict[str, Any]]:
        """
        Get all custom translations for a language
        """
        collection = self._get_or_create_collection(language)
        if not collection:
            return []

        try:
            # Get all entries and filter for custom ones
            results = collection.get(
                include=["documents", "metadatas"]
            )

            custom_translations = []
            for i, metadata in enumerate(results["metadatas"]):
                if metadata.get("custom"):
                    custom_translations.append({
                        "id": results["ids"][i],
                        "msgid": results["documents"][i],
                        "msgstr": metadata.get("msgstr", ""),
                        "module": metadata.get("module", ""),
                        "source": metadata.get("source", ""),
                        "confidence": metadata.get("confidence", 1.0),
                        "added_at": metadata.get("added_at", "")
                    })

            return custom_translations[:limit]

        except Exception as e:
            logger.error(f"Error getting custom translations: {e}")
            return []


# Usage example
if __name__ == "__main__":
    from pathlib import Path

    # Initialize
    cache_dir = Path(".odoo_mcp_cache")
    manager = ChromaTranslationManager(cache_dir)

    # Build index
    addons_paths = [
        Path("/Users/xfanis/PycharmProjects/modooli/addons-md/modooli_stock_regrading"),
        Path("/Users/xfanis/PycharmProjects/modooli/addons-md/modooli_purchase"),
    ]
    custom_dir = Path("/Users/xfanis/PycharmProjects/modooli/addons-md/i18n/ru")

    stats = manager.build_translation_index(
        addons_paths,
        "ru",
        # custom_dir
    )
    print(f"Index built: {stats}")

    # Translate terms
    terms = ["Product", "Status", "Customer"]
    results = manager.translate_terms(terms, "ru")

    for result in results:
        print(f"\n{result['msgid']}:")
        if result['status'] == 'exact':
            print(f"  ✓ {result['msgstr']} (module: {result['module']}, score: {result['score']})")
        elif result['status'] == 'similar':
            print(f"  Similar translations:")
            for sug in result.get('suggestions', []):
                print(f"    • {sug['msgstr']} (module: {sug['module']}, score: {sug['score']})")
        else:
            print(f"  ✗ Not found")

    # Get stats
    stats = manager.get_stats("ru")
    print(f"\nStats: {stats}")
