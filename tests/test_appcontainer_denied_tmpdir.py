"""A denied temp directory fails fast in the AppContainer lane (NF-2026-03050).

CPython's ``tempfile`` retries a ``PermissionError`` from ``mkdir`` up to
``TMP_MAX`` (2**31) times when ``os.access`` calls the directory writable, so
pytest's cache plugin hung a finished run in a tree the container may not
write.  The site module bounds that retry, and the sandboxed pytest argv drops
the cache plugin.
"""

import ctypes
import errno
import importlib.util
import os
import tempfile

import pytest

import aiworkhub.windows_appcontainer as wac
from aiworkhub import runtime_temp

_RUNAWAY = 10_000  # far above any bound; reached only if the retry is unbounded


def _appcontainer_site(name="aiworkhub_appcontainer_site_denied_tmpdir"):
    """The shim, loaded under a name other than ``sitecustomize``: its
    functions, without it patching this test process."""
    path = os.path.join(wac.APPCONTAINER_PYTHON_SITE, "sitecustomize.py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(
    not hasattr(ctypes, "WinDLL"),
    reason="the AppContainer site module loads kernel32 through ctypes.WinDLL",
)
def test_mkdtemp_in_a_denied_directory_raises_within_a_bounded_number_of_attempts(
    monkeypatch, tmp_path
):
    site = _appcontainer_site()
    monkeypatch.setattr(tempfile, "TMP_MAX", tempfile.TMP_MAX)  # restored at teardown
    site._bound_tempfile_retries(tempfile)
    assert tempfile.TMP_MAX == site._TMP_MAX_ATTEMPTS
    attempts = []

    def denied_mkdir(path, *args, **kwargs):
        attempts.append(path)
        if len(attempts) >= _RUNAWAY:
            raise RuntimeError("tempfile retried a denied mkdir without bound")
        raise PermissionError(errno.EACCES, "Access is denied", path)

    monkeypatch.setattr(os, "mkdir", denied_mkdir)
    with pytest.raises(OSError) as caught:
        tempfile.mkdtemp(dir=str(tmp_path))
    assert not isinstance(caught.value, RuntimeError)
    assert 1 <= len(attempts) <= site._TMP_MAX_ATTEMPTS


@pytest.mark.skipif(
    not hasattr(ctypes, "WinDLL"),
    reason="the AppContainer site module loads kernel32 through ctypes.WinDLL",
)
def test_name_collisions_still_retry_after_the_bound(monkeypatch, tmp_path):
    site = _appcontainer_site()
    monkeypatch.setattr(tempfile, "TMP_MAX", tempfile.TMP_MAX)
    site._bound_tempfile_retries(tempfile)
    real_mkdir = os.mkdir
    calls = []

    def colliding_mkdir(path, *args, **kwargs):
        calls.append(path)
        if len(calls) <= 5:
            raise FileExistsError(errno.EEXIST, "exists", path)
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "mkdir", colliding_mkdir)
    made = tempfile.mkdtemp(dir=str(tmp_path))
    assert os.path.isdir(made)
    assert len(calls) == 6


def test_sandboxed_pytest_argv_gains_no_cacheprovider_exactly_once():
    argv = ["python", "-m", "pytest", "-q", "tests/test_x.py"]
    once = runtime_temp.pytest_no_cacheprovider_argv(argv)
    assert once == [*argv, "-p", "no:cacheprovider"]
    assert runtime_temp.pytest_no_cacheprovider_argv(once) == once
    assert argv == ["python", "-m", "pytest", "-q", "tests/test_x.py"]


@pytest.mark.parametrize(
    "declared",
    [["-p", "no:cacheprovider"], ["-pno:cacheprovider"]],
)
def test_declared_no_cacheprovider_is_not_repeated(declared):
    argv = ["python", "-m", "pytest", *declared, "-q"]
    assert runtime_temp.pytest_no_cacheprovider_argv(argv) == argv


@pytest.mark.parametrize("option", ["--lf", "--cache-clear", "--cache-show=*"])
def test_cache_plugin_options_keep_the_plugin(option):
    argv = ["python", "-m", "pytest", "-q", option]
    assert runtime_temp.pytest_no_cacheprovider_argv(argv) == argv


def test_no_cacheprovider_goes_before_the_double_dash():
    argv = ["python", "-m", "pytest", "-q", "--", "-p", "no:cacheprovider"]
    result = runtime_temp.pytest_no_cacheprovider_argv(argv)
    assert result == ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--", "-p", "no:cacheprovider"]
    assert result.index("no:cacheprovider") < result.index("--")


def test_host_argv_without_a_scratch_is_unchanged_by_the_basetemp_helper():
    argv = ["python", "-m", "pytest", "-q"]
    assert runtime_temp.pytest_basetemp_argv(argv, None) == argv
    assert "no:cacheprovider" not in runtime_temp.pytest_basetemp_argv(argv, None)
