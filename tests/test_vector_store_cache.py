"""Real filesystem, deterministic threads and spawn-process cache contracts."""
import copy
import hashlib
import io
import json
import multiprocessing
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import zipfile

import numpy as np
import pytest
import app.ai.vector_store as vs


class Model:
    calls = 0

    def __init__(self, name, revision):
        self.revision = revision
        self.device = SimpleNamespace(type="cpu")
        self.max_seq_length = 128
        self.truncate_dim = None
        self.prompts = {}
        self.default_prompt_name = None
        self.calls = 0

    def __iter__(self):
        return iter([])

    def get_backend(self):
        return "torch"

    def get_sentence_embedding_dimension(self):
        return 2

    def encode(self, texts, show_progress_bar=False):
        self.calls += 1
        return np.array([[len(t) + 1., 1.] for t in texts], dtype=np.float32)


@pytest.fixture
def environment(tmp_path, monkeypatch):
    monkeypatch.setattr(vs, "_INDEX_PATH", tmp_path / "habit_embeddings.pkl")
    monkeypatch.setattr(vs.HabitVectorStore, "_instance", None)
    constructor = Mock(side_effect=Model)
    monkeypatch.setattr(vs, "SentenceTransformer", constructor)
    return tmp_path, constructor


def reset():
    vs.HabitVectorStore._instance = None


def cache(path):
    return next(path.glob("*.npz"))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_C01_C02_C07_first_write_and_reuse(environment):
    path, ctor = environment
    first = vs.HabitVectorStore()
    assert first.model.calls == 1
    assert ctor.call_args.kwargs == {"revision": vs._MODEL_REVISION}
    with np.load(cache(path), allow_pickle=False) as data:
        assert set(data.files) == {"embeddings", "metadata"}
        assert data["metadata"].dtype == np.uint8
        assert json.loads(data["metadata"].tobytes())["revision"] == vs._MODEL_REVISION
    reset()
    assert vs.HabitVectorStore().model.calls == 0
    cache(path).unlink()
    reset()
    assert vs.HabitVectorStore().model.calls == 1


@pytest.mark.parametrize("change", ["name", "tags", "category", "add", "delete", "order", "revision", "dimension",
                                    "format", "config"])
def test_C03_C04_C05_C06_fingerprint_changes(environment, monkeypatch, change):
    path, _ = environment
    first = vs.HabitVectorStore()
    old_names = {x.name for x in path.glob("*.npz")}
    templates = copy.deepcopy(vs.HABIT_TEMPLATES)
    if change in ("name", "category"):
        templates[0][change] += " changed"
    elif change == "tags":
        templates[0]["tags"].append("changed")
    elif change == "add":
        templates.append(copy.deepcopy(templates[0]))
    elif change == "delete":
        templates.pop()
    elif change == "order":
        templates.reverse()
    elif change == "revision":
        monkeypatch.setattr(vs, "_MODEL_REVISION", "a" * 40)
    elif change == "dimension":
        monkeypatch.setattr(Model, "get_sentence_embedding_dimension", lambda self: 3)
        monkeypatch.setattr(Model, "encode", lambda self, texts, **kwargs: np.ones((len(texts), 3), dtype=np.float32))
    elif change == "format":
        monkeypatch.setattr(vs, "_FORMAT_VERSION", 2)
    else:
        monkeypatch.setattr(Model, "get_backend", lambda self: "other")
    monkeypatch.setattr(vs, "HABIT_TEMPLATES", templates)
    reset()
    second = vs.HabitVectorStore()
    assert len({x.name for x in path.glob("*.npz")} - old_names) == 1
    assert second.templates == templates
    assert first.templates is not templates
    if change == "order":
        expected = second.model.encode([f"{t['name']} {' '.join(t['tags'])} {t['category']}" for t in templates])
        np.testing.assert_equal(second._embeddings, expected)


def test_non_embedding_fields_and_snapshot(environment, monkeypatch):
    path, _ = environment
    first = vs.HabitVectorStore()
    templates = copy.deepcopy(vs.HABIT_TEMPLATES)
    templates[0]["frequency"] = "changed"
    monkeypatch.setattr(vs, "HABIT_TEMPLATES", templates)
    reset()
    second = vs.HabitVectorStore()
    assert second.model.calls == 0
    templates[0]["name"] = "mutated externally"
    assert second.templates[0]["name"] != templates[0]["name"]
    assert len(list(path.glob("*.npz"))) == 1
    assert first._initialized


@pytest.mark.parametrize("bad", ["truncated", "object", "nan", "inf", "zero", "shape", "metadata", "extra",
                                 "duplicate", "huge", "version", "fingerprint"])
def test_C08_C09_corruption_rebuild(environment, bad):
    path, _ = environment
    first = vs.HabitVectorStore()
    file = cache(path)
    with np.load(file, allow_pickle=False) as data:
        array, metadata = data["embeddings"], data["metadata"]
    if bad == "truncated":
        file.write_bytes(b"PK")
    elif bad in ("extra", "duplicate", "huge"):
        with zipfile.ZipFile(file, "w") as archive:
            buf = io.BytesIO()
            if bad == "huge":
                header = {"descr": "<f8", "fortran_order": False, "shape": (10**12, 2)}
                np.lib.format.write_array_header_1_0(buf, header)
            else:
                np.save(buf, array)
            archive.writestr("embeddings.npy", buf.getvalue())
            other = io.BytesIO()
            np.save(other, metadata)
            archive.writestr("metadata.npy", other.getvalue())
            if bad != "huge":
                archive.writestr("metadata.npy" if bad == "duplicate" else "extra", b"bad")
    else:
        if bad == "object":
            array = np.full(array.shape, None, dtype=object)
        elif bad in ("nan", "inf", "zero"):
            array[0] = {"nan": np.nan, "inf": np.inf, "zero": 0}[bad]
        elif bad == "shape":
            array = array[:-1]
        elif bad in ("version", "fingerprint"):
            meta = json.loads(metadata.tobytes())
            meta["format_version" if bad == "version" else "revision"] = "different"
            metadata = np.frombuffer(json.dumps(meta).encode(), dtype=np.uint8)
        else:
            metadata = np.frombuffer(b"not json", dtype=np.uint8)
        np.savez(file, embeddings=array, metadata=metadata)
    reset()
    second = vs.HabitVectorStore()
    assert second.model.calls == 1
    np.testing.assert_equal(first._embeddings, second._embeddings)


@pytest.mark.parametrize("failure", ["write", "flush", "fsync", "replace", "validate"])
def test_C10_atomic_failure_keeps_old_file(environment, monkeypatch, failure):
    path, _ = environment
    store = vs.HabitVectorStore()
    file = cache(path)
    original = digest(file)
    manifest = vs._manifest(store.model, [f"{t['name']} {' '.join(t['tags'])} {t['category']}"
                                          for t in store.templates])

    def fail(*args, **kwargs):
        if failure == "write":
            args[0].write(b"partial")
        raise OSError("synthetic I/O failure")
    if failure == "flush":
        original_temporary = vs.tempfile.NamedTemporaryFile

        def bad_flush(*args, **kwargs):
            handle = original_temporary(*args, **kwargs)
            handle.flush = Mock(side_effect=OSError("flush failed"))
            return handle

        monkeypatch.setattr(vs.tempfile, "NamedTemporaryFile", bad_flush)
    target = {"flush": (vs.tempfile, "NamedTemporaryFile"),
              "write": (vs.np, "savez"), "fsync": (vs.os, "fsync"), "replace": (vs.os, "replace"),
              "validate": (vs, "_read_cache")}[failure]
    if failure != "flush":
        monkeypatch.setattr(*target, fail)
    with pytest.raises(OSError):
        vs._write_cache(file, manifest, store._embeddings)
    assert digest(file) == original
    assert not list(path.glob("*.tmp"))


def test_C11_C12_retry_and_C15_queries(environment, monkeypatch):
    _, ctor = environment
    ctor.side_effect = [RuntimeError("model failure"), Model("test", vs._MODEL_REVISION)]
    with pytest.raises(RuntimeError):
        vs.HabitVectorStore()
    assert not vs.HabitVectorStore._instance._initialized
    assert not hasattr(vs.HabitVectorStore._instance, "model")
    store = vs.HabitVectorStore()
    store.search("normal")
    original = store.model.encode
    monkeypatch.setattr(store.model, "encode", Mock(side_effect=ValueError("query failure")))
    with pytest.raises(ValueError):
        store.search("bad")
    assert vs.HabitVectorStore() is store
    monkeypatch.setattr(store.model, "encode", original)
    assert store.search("normal")
    assert ctor.call_count == 2


def test_C13_threads_wait_for_complete_state(environment):
    _, ctor = environment
    entered, release, second_started = threading.Event(), threading.Event(), threading.Event()

    def construct(name, revision):
        entered.set()
        assert release.wait(15)
        return Model(name, revision)
    ctor.side_effect = construct

    def second():
        second_started.set()
        return vs.HabitVectorStore()
    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(vs.HabitVectorStore)
        assert entered.wait(15)
        b = pool.submit(second)
        assert second_started.wait(15)
        assert not a.done() and not b.done()
        release.set()
        first, other = a.result(15), b.result(15)
    assert first is other and first._initialized
    assert first.model is not None and first._embeddings is not None
    assert ctor.call_count == 1


def process_writer(directory, barrier, queue, published, release):
    try:
        vs._INDEX_PATH = Path(directory) / "habit_embeddings.pkl"
        vs.HabitVectorStore._instance = None

        class ConcurrentModel(Model):

            def encode(self, texts, show_progress_bar=False):
                barrier.wait(30)
                return super().encode(texts, show_progress_bar)
        vs.SentenceTransformer = ConcurrentModel
        store = vs.HabitVectorStore()
        published.set()
        assert release.wait(30)
        queue.put((True, store._initialized))
    except Exception as error:
        queue.put((False, type(error).__name__))


def test_C14_spawn_writers_and_reader(environment):
    path, _ = environment
    context = multiprocessing.get_context("spawn")
    barrier, queue = context.Barrier(3), context.Queue()
    published = [context.Event(), context.Event()]
    release = context.Event()
    workers = [context.Process(target=process_writer, args=(str(path), barrier, queue, event, release))
               for event in published]
    for worker in workers:
        worker.start()
    try:
        barrier.wait(30)
        # Windows may reject replace while a reader holds a handle. Here
        # both writers publish independently before inspection; both remain alive.
        ready = [event.wait(30) for event in published]
        if not all(ready):
            release.set()
            for worker in workers:
                worker.join(30)
            failures = [queue.get(timeout=5) for _ in workers]
            pytest.fail(f"publication failed: {failures}")
        with np.load(cache(path), allow_pickle=False) as data:
            manifest = json.loads(data["metadata"].tobytes())
        vs._read_cache(cache(path), manifest)
        release.set()
        for worker in workers:
            worker.join(30)
            assert worker.exitcode == 0
        assert [queue.get(timeout=10) for _ in workers] == [(True, True), (True, True)]
        with np.load(cache(path), allow_pickle=False) as data:
            manifest = json.loads(data["metadata"].tobytes())
        vs._read_cache(cache(path), manifest)
        assert not list(path.glob("*.tmp"))
    finally:
        release.set()
        for worker in workers:
            worker.join(30)
        queue.close()


def test_pickle_untouched_and_permission_propagates(environment, monkeypatch):
    path, _ = environment
    legacy = path / "habit_embeddings.pkl"
    legacy.write_bytes(b"legacy must never be deserialized")
    before = digest(legacy)
    vs.HabitVectorStore()
    assert digest(legacy) == before
    reset()
    monkeypatch.setattr(vs, "_read_cache", Mock(side_effect=PermissionError("denied")))
    with pytest.raises(PermissionError):
        vs.HabitVectorStore()
    assert not vs.HabitVectorStore._instance._initialized
    assert digest(legacy) == before


@pytest.mark.parametrize("phase", ["encode", "write"])
def test_failed_build_does_not_publish_ready(environment, monkeypatch, phase):
    _, _ctor = environment
    if phase == "encode":
        monkeypatch.setattr(Model, "encode", Mock(side_effect=ValueError("encode failed")))
    else:
        monkeypatch.setattr(vs, "_write_cache", Mock(side_effect=OSError("write failed")))
    with pytest.raises((ValueError, OSError)):
        vs.HabitVectorStore()
    assert not vs.HabitVectorStore._instance._initialized
    assert not hasattr(vs.HabitVectorStore._instance, "model")


def test_legacy_never_sent_to_reader(environment, monkeypatch):
    path, _ = environment
    legacy = path / "habit_embeddings.pkl"
    legacy.write_bytes(b"legacy bytes")
    before = digest(legacy)
    reader = Mock(wraps=vs._read_cache)
    monkeypatch.setattr(vs, "_read_cache", reader)
    vs.HabitVectorStore()
    assert all(call.args[0] != legacy for call in reader.call_args_list)
    assert digest(legacy) == before


class ObservedLock:
    def __init__(self, attempted):
        self.lock = threading.RLock()
        self.attempted = attempted

    def __enter__(self):
        if threading.current_thread().name == "cache-contender":
            self.attempted.set()
        self.lock.acquire()
        return self

    def __exit__(self, *args):
        self.lock.release()


def test_C13_A_lock_entry_is_observed(environment, monkeypatch):
    _, ctor = environment
    entered, attempted, release = threading.Event(), threading.Event(), threading.Event()
    monkeypatch.setattr(vs.HabitVectorStore, "_lock", ObservedLock(attempted))

    def construct(name, revision):
        entered.set()
        assert release.wait(30)
        return Model(name, revision)

    ctor.side_effect = construct

    def contend():
        threading.current_thread().name = "cache-contender"
        return vs.HabitVectorStore()

    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(vs.HabitVectorStore)
        try:
            assert entered.wait(30)
            b = pool.submit(contend)
            assert attempted.wait(30)
            assert not b.done()
            assert not vs.HabitVectorStore._instance._initialized
            assert not hasattr(vs.HabitVectorStore._instance, "model")
        finally:
            release.set()
        first, second = a.result(30), b.result(30)
    assert first is second and first._initialized
    assert first.model is not None and first._embeddings is not None
    assert ctor.call_count == 1


def test_C13_C_parallel_queries(environment):
    _, ctor = environment
    store = vs.HabitVectorStore()
    baseline = store.search("normal")
    gate = threading.Barrier(5)

    def query():
        gate.wait(30)
        return store.search("normal")

    with ThreadPoolExecutor(4) as pool:
        futures = [pool.submit(query) for _ in range(4)]
        gate.wait(30)
        assert all(f.result(30) == baseline for f in futures)
    assert ctor.call_count == 1
    assert store._initialized


def linux_cache_worker(role, directory, start, encode_gate, observed, done, queue):
    import time
    try:
        vs._INDEX_PATH = Path(directory) / "habit_embeddings.pkl"
        vs.HabitVectorStore._instance = None
        texts = [f"{t['name']} {' '.join(t['tags'])} {t['category']}" for t in vs.HABIT_TEMPLATES]
        manifest = vs._manifest(Model("test", vs._MODEL_REVISION), texts)
        fingerprint = hashlib.sha256(vs._json_bytes(manifest)).hexdigest()
        file = Path(directory) / f"habit_embeddings-v1-{fingerprint}.npz"
        start.wait(60)
        if role == "reader":
            reads, misses = 0, 0
            deadline = time.monotonic() + 60
            while not all(event.is_set() for event in done):
                assert time.monotonic() < deadline
                try:
                    matrix = vs._read_cache(file, manifest)
                except FileNotFoundError:
                    misses += 1
                    continue
                assert matrix.dtype == np.dtype("float32")
                reads += 1
                observed.set()
            vs._read_cache(file, manifest)
            assert reads > 0
            queue.put({"role": role, "reads": reads, "missing_before_publish": misses})
        else:
            index = int(role[-1])

            class RacingModel(Model):
                def encode(self, texts, show_progress_bar=False):
                    encode_gate.wait(60)
                    return super().encode(texts, show_progress_bar)

            vs.SentenceTransformer = RacingModel
            store = vs.HabitVectorStore()
            assert observed.wait(60)
            for generation in range(12):
                matrix = store._embeddings * np.float32(generation + 1)
                vs._write_cache(file, manifest, matrix)
            done[index].set()
            queue.put({"role": role, "publications": 13})
    except Exception as error:
        queue.put({"role": role, "error_type": type(error).__name__})
        if role != "reader":
            done[int(role[-1])].set()
        raise


def test_C14_linux_live_reader(environment):
    path, _ = environment
    context = multiprocessing.get_context("spawn")
    start, encode_gate = context.Barrier(4), context.Barrier(2)
    observed, done, queue = context.Event(), [context.Event(), context.Event()], context.Queue()
    workers = [context.Process(target=linux_cache_worker,
                               args=(role, str(path), start, encode_gate, observed, done, queue))
               for role in ("writer0", "writer1", "reader")]
    for worker in workers:
        worker.start()
    try:
        start.wait(60)
        for worker in workers:
            worker.join(90)
        assert all(not worker.is_alive() and worker.exitcode == 0 for worker in workers)
        results = [queue.get(timeout=10) for _ in workers]
        assert all("error_type" not in result for result in results)
        assert not list(path.glob("*.tmp"))
        print("LINUX_CONCURRENCY", json.dumps(results, sort_keys=True))
    finally:
        for worker in workers:
            worker.join(90)
        queue.close()


def test_dtype_contract_rejects_float64(environment):
    _, _ctor = environment
    store = vs.HabitVectorStore()
    texts = [f"{t['name']} {' '.join(t['tags'])} {t['category']}" for t in store.templates]
    manifest = vs._manifest(store.model, texts)
    assert manifest["dtype"] == "float32"
    assert store._embeddings.dtype == np.dtype("float32")
    with pytest.raises(vs.CacheInvalid):
        vs._validate_matrix(store._embeddings.astype(np.float64), manifest)


def test_symlink_cache_is_rejected(environment):
    path, _ctor = environment
    store = vs.HabitVectorStore()
    alias = path / "alias.npz"
    alias.symlink_to(cache(path))
    texts = [f"{t['name']} {' '.join(t['tags'])} {t['category']}" for t in store.templates]
    with pytest.raises(OSError, match="cache_path_unsafe"):
        vs._read_cache(alias, vs._manifest(store.model, texts))
