"""torch intra-op thread cap in each Celery pool child (torch_threads.cap,
from tasks._cap_torch_threads at worker_process_init)."""
import subprocess
import sys
import types
from pathlib import Path

import pytest

import torch_threads

ROOT = Path(__file__).resolve().parent.parent


class _FakeTorch(types.ModuleType):
    def __init__(self, intra_raises=False, inter_raises=False):
        super().__init__("torch")
        self.n, self.inter = 12, 12
        self._intra_raises, self._inter_raises = intra_raises, inter_raises

    def set_num_threads(self, n):
        if self._intra_raises:
            raise RuntimeError("x")
        self.n = n

    def get_num_threads(self):
        return self.n

    def set_num_interop_threads(self, n):
        if self._inter_raises:
            raise RuntimeError("inter-op work has started")
        self.inter = n


@pytest.fixture(autouse=True)
def _clean_hook():
    yield
    torch_threads._remove_hook()


def test_off_for_zero_or_none():
    assert torch_threads.cap(0) == "off"
    assert torch_threads.cap(None) == "off"


def test_applies_now_when_torch_is_already_imported(monkeypatch):
    fake = _FakeTorch()
    monkeypatch.setitem(sys.modules, "torch", fake)
    assert torch_threads.cap(2) == "applied: intra 2, interop set"
    assert fake.n == 2
    assert fake.inter == 2
    assert not any(isinstance(f, torch_threads._OnTorchImport) for f in sys.meta_path)


def test_interop_already_started_keeps_it_and_still_caps_intra(monkeypatch):
    fake = _FakeTorch(inter_raises=True)
    monkeypatch.setitem(sys.modules, "torch", fake)
    assert torch_threads.cap(2) == "applied: intra 2, interop kept (RuntimeError)"
    assert fake.n == 2


def test_never_raises(monkeypatch):
    monkeypatch.setitem(sys.modules, "torch", _FakeTorch(intra_raises=True))
    assert torch_threads.cap(2) == "applied: intra failed: RuntimeError"
    assert torch_threads.cap("junk").startswith("failed: ")


def test_without_torch_it_waits_for_the_import(monkeypatch):
    monkeypatch.delitem(sys.modules, "torch", raising=False)
    assert torch_threads.cap(2) == "on import"
    assert any(isinstance(f, torch_threads._OnTorchImport) for f in sys.meta_path)
    assert torch_threads.status() == "on import"


def test_the_hook_ignores_other_modules():
    assert torch_threads._OnTorchImport().find_spec("json") is None


def test_real_torch_is_capped_at_its_first_import_even_after_a_probe():
    """In a fresh interpreter (as a pool child): cap before torch is loaded,
    a find_spec-only probe (transformers does one), then the import."""
    code = ("import sys, importlib.util; sys.path.insert(0, '.'); import torch_threads; "
            "print(torch_threads.cap(2)); importlib.util.find_spec('torch'); "
            "print('torch' in sys.modules); import torch; "
            "print(torch.get_num_threads(), torch_threads.status(), "
            "any(type(f).__name__ == '_OnTorchImport' for f in sys.meta_path))")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
                         timeout=120, env={"PATH": "/usr/bin:/bin", "HF_HUB_OFFLINE": "1"}).stdout
    lines = out.strip().splitlines()
    assert lines[0] == "on import"
    assert lines[1] == "False"                 # the probe didn't load torch
    assert lines[2] == "2 intra 2, interop set False"


def test_the_worker_child_handler_uses_the_config_count(monkeypatch):
    import config
    import tasks
    seen = []
    monkeypatch.setattr(config, "TORCH_WORKER_THREADS", 3)
    monkeypatch.setattr(torch_threads, "cap", lambda n: seen.append(n) or "on import")
    tasks._cap_torch_threads()
    assert seen == [3]
    monkeypatch.setattr(torch_threads, "cap", lambda n: 1 / 0)
    tasks._cap_torch_threads()                  # never raises: the child still starts


def test_the_handler_is_on_worker_process_init():
    import tasks
    from celery.signals import worker_process_init
    assert tasks._cap_torch_threads.__name__ in repr(worker_process_init.receivers)
