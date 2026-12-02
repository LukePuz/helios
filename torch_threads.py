"""torch intra-op thread cap for a Celery pool child, set at run time.

torch's default intra-op pool is one thread per physical core (12 here).
Under load one CPU MiniLM encode then spent 1.5-2.5 CPU-s spinning
(11-24 09:33-09:45, load 30-38), on the cores the 7B screener uses.
Any count below the default changes some MiniLM embeddings by float
rounding (at most 1.7e-7 on 80 real titles; every count from 1 to 8 gives
the same vectors, and set at run time or by OMP_NUM_THREADS at start gives
the same vectors too); see the 1129 CHANGELOG.

cap(n) applies torch.set_num_threads(n) now if torch is already imported,
else when this process first imports it (a one-shot import hook), so a child
that never embeds never loads torch. tasks._cap_torch_threads calls it in
every Celery pool child (worker_process_init). Never raises.
"""
import importlib.abc
import importlib.machinery
import logging
import sys

log = logging.getLogger(__name__)

_state = {"n": None, "status": None}


def _apply(torch, n: int) -> str:
    """set_num_threads(n), and set_num_interop_threads(n) where torch still
    allows it (only before any inter-op work starts). A status string."""
    try:
        torch.set_num_threads(n)
    except Exception as e:
        return f"intra failed: {type(e).__name__}"
    try:
        torch.set_num_interop_threads(n)
        inter = "set"
    except Exception as e:      # RuntimeError once inter-op work has started
        inter = f"kept ({type(e).__name__})"
    return f"intra {torch.get_num_threads()}, interop {inter}"


class _OnTorchImport(importlib.abc.MetaPathFinder):
    """Finds torch on sys.path (importlib.machinery.PathFinder, so no
    recursion through sys.meta_path) and runs _apply right after its module
    code has executed. It stays installed through find_spec-only probes
    (transformers' is_torch_available calls importlib.util.find_spec("torch")
    without importing) and removes itself once torch has loaded."""

    def find_spec(self, name, path=None, target=None):
        if name != "torch":
            return None
        try:
            spec = importlib.machinery.PathFinder.find_spec(name, path)
        except Exception:
            return None
        if spec is None or spec.loader is None or not hasattr(spec.loader, "exec_module"):
            return spec
        loader, n = spec.loader, _state["n"]
        original = loader.exec_module

        def exec_module(module):
            original(module)
            _remove_hook()
            try:
                _state["status"] = _apply(module, n)
            except Exception as e:
                _state["status"] = f"failed: {type(e).__name__}"
        loader.exec_module = exec_module
        return spec


def _remove_hook() -> None:
    sys.meta_path[:] = [f for f in sys.meta_path if not isinstance(f, _OnTorchImport)]


def cap(n) -> str:
    """Cap torch's intra-op threads at n in this process (see the module
    note). Returns "off", "applied: ...", "on import" or "failed: ...".
    Never raises."""
    try:
        n = int(n or 0)
        if n < 1:
            return "off"
        _state["n"] = n
        torch = sys.modules.get("torch")
        if torch is not None:
            _state["status"] = _apply(torch, n)
            return f"applied: {_state['status']}"
        _remove_hook()
        sys.meta_path.insert(0, _OnTorchImport())
        _state["status"] = "on import"
        return "on import"
    except Exception as e:
        return f"failed: {type(e).__name__}"


def status() -> str | None:
    """What cap last did in this process (after a deferred apply, its result)."""
    return _state["status"]
