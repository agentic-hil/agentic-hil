"""The device-lock root of the test process that started this child (#1081).

tests/conftest.py puts this directory on the PYTHONPATH of the children the
suite starts, and names the root in AGENTIC_HIL_TEST_MACHINE_DEVICE_LOCK_ROOT,
so every child that inherits that environment takes its device locks where the
test process looks. Nothing is changed until agentic_hil.bench is imported. A
child that never imports the package, a build or debugger child, or an
interpreter without it is left alone and prints nothing.

It imports nothing from tests/. It is never named tests/sitecustomize.py, which
would sit on the path of children that bring their own sitecustomize.
"""

import importlib.abc
import os
import pathlib
import sys

_VARIABLE = "AGENTIC_HIL_TEST_MACHINE_DEVICE_LOCK_ROOT"
_MODULE = "agentic_hil.bench"


class _SetTheRoot(importlib.abc.Loader):
    """The loader the import system would have used, and then the root the variable names."""

    def __init__(self, loader):
        self._loader = loader

    def create_module(self, spec):
        create = getattr(self._loader, "create_module", None)
        return create(spec) if create is not None else None

    def exec_module(self, module):
        self._loader.exec_module(module)
        root = os.environ.get(_VARIABLE)
        if root:
            module.MACHINE_DEVICE_LOCK_ROOT = pathlib.Path(root)

    def __getattr__(self, name):
        if name == "_loader":
            raise AttributeError(name)
        return getattr(self._loader, name)


class _Finder(importlib.abc.MetaPathFinder):
    """Finds agentic_hil.bench where the import system would, and wraps the loader it finds."""

    def find_spec(self, fullname, path, target=None):
        if fullname != _MODULE or not os.environ.get(_VARIABLE):
            return None
        for finder in sys.meta_path:
            if finder is self:
                continue
            find = getattr(finder, "find_spec", None)
            if find is None:
                continue
            try:
                spec = find(fullname, path, target)
            except Exception:
                continue
            if spec is not None:
                if spec.loader is not None:
                    spec.loader = _SetTheRoot(spec.loader)
                return spec
        return None


if os.environ.get(_VARIABLE):
    sys.meta_path.insert(0, _Finder())
