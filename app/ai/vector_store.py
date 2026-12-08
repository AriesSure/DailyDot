"""Vector store for RAG — uses sentence-transformers + explicit cosine similarity."""

import os
import copy
import hashlib
import json
import stat
import tempfile
import zipfile
import zlib
from importlib.metadata import version
from threading import RLock
import numpy as np
from pathlib import Path

from sentence_transformers import SentenceTransformer

from app.ai.knowledge_base import HABIT_TEMPLATES

# Lightweight multilingual model — good for Chinese + English queries
_MODEL_NAME = "paraphrase-multilingual-MiniLM-L12-v2"
_MODEL_REVISION = "e8f8c211226b894fcb81acc59f3b34ba3efd5f42"
_FORMAT_VERSION = 1
_INDEX_PATH = Path(__file__).resolve().parent.parent / "data" / "habit_embeddings.pkl"


def _normalize_rows(embeddings):
    """L2-normalise rows of a 2-d array.

    Raises ``ValueError`` if NaN, Inf, or zero-norm rows are present.
    """
    array = np.asarray(embeddings, dtype=float)

    if not np.all(np.isfinite(array)):
        raise ValueError("Embeddings contain NaN or Inf values")

    norms = np.linalg.norm(array, axis=1, keepdims=True)

    if np.any(norms == 0):
        raise ValueError("Cannot normalize zero-norm embeddings")

    normalized = array / norms

    if not np.all(np.isfinite(normalized)):
        raise ValueError("Normalized embeddings contain NaN or Inf values")

    return normalized


class HabitVectorStore:
    """In-memory vector store with cosine-similarity search.

    Singleton pattern: the model is loaded once and reused across requests.
    """

    _instance = None

    _lock = RLock()

    def __new__(cls):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self):
        with self._lock:
            if self._initialized:
                return
            model = SentenceTransformer(_MODEL_NAME, revision=_MODEL_REVISION)
            templates = copy.deepcopy(HABIT_TEMPLATES)
            texts = [f"{t['name']} {' '.join(t['tags'])} {t['category']}" for t in templates]
            manifest = _manifest(model, texts)
            fingerprint = hashlib.sha256(_json_bytes(manifest)).hexdigest()
            path = _INDEX_PATH.parent / f"habit_embeddings-v1-{fingerprint}.npz"
            embeddings = _load_or_build(path, manifest, model, texts)
            self.model, self.templates, self._embeddings = model, templates, embeddings
            self._initialized = True

    def search(self, query: str, k: int = 5) -> list[dict]:
        """Return top-*k* most similar habit templates for *query* (explicit cosine)."""
        if not isinstance(query, str):
            raise ValueError("Query must be a string")
        if type(k) is not int:
            raise TypeError("k must be an integer")
        if not query.strip() or k <= 0:
            return []

        query_emb = self.model.encode([query], show_progress_bar=False)

        # Normalise both document and query embeddings at runtime for cosine.
        # Cache stores raw (non-normalised) embeddings; no cache migration needed.
        document_embs = _normalize_rows(self._embeddings)
        query_emb = _normalize_rows(query_emb)

        scores = np.dot(document_embs, query_emb.T).flatten()
        if not np.all(np.isfinite(scores)):
            raise ValueError("Scores contain NaN or Inf values")
        top_indices = np.argsort(scores)[::-1][:k]

        results = []
        for idx in top_indices:
            t = dict(self.templates[idx])
            t["score"] = float(scores[idx])
            results.append(t)
        return results


class CacheInvalid(ValueError):
    """Recoverable cache inconsistency, never a model or filesystem error."""


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _manifest(model, texts):
    return {
        "format_version": _FORMAT_VERSION, "dtype": "float32",
        "text_sha256": hashlib.sha256(_json_bytes(texts)).hexdigest(),
        "rows": len(texts), "dimension": model.get_sentence_embedding_dimension(),
        "model_id": _MODEL_NAME, "revision": _MODEL_REVISION,
        "config": {
            "versions": {name: version(name) for name in
                         ("sentence-transformers", "transformers", "tokenizers", "torch")},
            "device": model.device.type, "max_seq_length": model.max_seq_length,
            "truncate_dim": model.truncate_dim, "prompts": model.prompts,
            "default_prompt_name": model.default_prompt_name,
            "modules": [module.get_config_dict() for module in model],
            "backend": model.get_backend(), "precision": "float32",
            "normalize_embeddings": False, "output_value": "sentence_embedding",
            "convert_to_numpy": True, "convert_to_tensor": False,
        },
    }


def _validate_matrix(array, manifest):
    if (array.dtype != np.dtype(manifest["dtype"])
            or array.shape != (manifest["rows"], manifest["dimension"])):
        raise CacheInvalid("cache_matrix_invalid")
    try:
        normalized = _normalize_rows(array)
        if not np.allclose(np.linalg.norm(normalized, axis=1), 1):
            raise ValueError("invalid norm")
    except ValueError:
        raise CacheInvalid("cache_matrix_invalid") from None


def _header(stream):
    magic = np.lib.format.read_magic(stream)
    if magic == (1, 0):
        result = np.lib.format.read_array_header_1_0(stream, max_header_size=8192)
    elif magic == (2, 0):
        result = np.lib.format.read_array_header_2_0(stream, max_header_size=8192)
    else:
        raise CacheInvalid("cache_header_version")
    return result, stream.tell()


def _read_cache(path, manifest):
    # Directory permissions are still required; a checksum is not authentication.
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or path.is_symlink():
        raise OSError("cache_path_unsafe")
    limit = manifest["rows"] * manifest["dimension"] * 8 + 131072
    if info.st_size > limit:
        raise CacheInvalid("cache_size_invalid")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as file:
        # With O_NOFOLLOW, validate the opened regular file; atomic replacement
        # may legitimately change the inode between lstat and open. All payload
        # bounds and manifest checks still apply to this same open handle.
        opened = os.fstat(file.fileno())
        if (not stat.S_ISREG(opened.st_mode) or opened.st_size > limit
                or (not getattr(os, "O_NOFOLLOW", 0)
                    and (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino))):
            raise OSError("cache_path_changed")
        try:
            with zipfile.ZipFile(file) as archive:
                members = archive.infolist()
                if len(members) != 2 or {m.filename for m in members} != {"embeddings.npy", "metadata.npy"}:
                    raise CacheInvalid("cache_members_invalid")
                for member in members:
                    if member.flag_bits & 1 or member.file_size > limit:
                        raise CacheInvalid("cache_member_size_invalid")
                    with archive.open(member) as stream:
                        (shape, fortran, dtype), offset = _header(stream)
                    if member.filename == "metadata.npy":
                        valid = dtype == np.dtype("uint8") and len(shape) == 1 and 0 < shape[0] <= 65536
                    else:
                        valid = (dtype == np.dtype(manifest["dtype"])
                                 and shape == (manifest["rows"], manifest["dimension"]))
                    if not valid or member.file_size != offset + math_product(shape) * dtype.itemsize:
                        raise CacheInvalid("cache_header_invalid")
            file.seek(0)
            with np.load(file, allow_pickle=False) as data:
                metadata = data["metadata"].tobytes()
                # Exact canonical bytes reject unknown/duplicate JSON fields and invalid UTF-8 alike.
                decoded = json.loads(metadata.decode("utf-8"))
                if isinstance(decoded, dict) and decoded.get("format_version") != manifest["format_version"]:
                    raise CacheInvalid("cache_version_expired")
                if metadata != _json_bytes(manifest):
                    raise CacheInvalid("cache_manifest_mismatch")
                matrix = data["embeddings"]
                _validate_matrix(matrix, manifest)
                return matrix
        except (ValueError, EOFError, zipfile.BadZipFile, UnicodeError,
                NotImplementedError, zlib.error) as error:
            if isinstance(error, CacheInvalid):
                raise
            raise CacheInvalid("cache_format_invalid") from None


def math_product(shape):
    result = 1
    for number in shape:
        result *= number
    return result


def _write_cache(path, manifest, matrix):
    _validate_matrix(matrix, manifest)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".habit-", suffix=".tmp", delete=False) as file:
            temporary = Path(file.name)
            np.savez(file, embeddings=matrix, metadata=np.frombuffer(_json_bytes(manifest), dtype=np.uint8))
            file.flush()
            os.fsync(file.fileno())
        _read_cache(temporary, manifest)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _load_or_build(path, manifest, model, texts):
    try:
        return _read_cache(path, manifest)
    except FileNotFoundError:
        pass
    except CacheInvalid:
        pass
    matrix = model.encode(texts, show_progress_bar=False)
    _write_cache(path, manifest, matrix)
    return matrix
