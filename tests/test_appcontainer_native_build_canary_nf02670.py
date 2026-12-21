"""NF-2026-02670: a real-spawn canary for compiled-language builds in the sandbox.

Owner priority: a worker on a C, C++ or C# project must be able to build inside
the Windows AppContainer.  Nothing here is mocked on the live side: every step
goes through ``worker_workspace._run_appcontainer_validation`` -- the production
validation lane, which composes ``windows_build_env.build_tool_env(
appcontainer=True)``, the request-scoped HOME/temp grants, the toolchain and
interpreter read grants, the TEMP trampoline, the dotnet prerestore and the
build-output-dir lane -- and ``launch_appcontainer`` spawns the real child.

The fixtures are written by the test itself, inside a sandbox-shaped tree
(``<repo>/.aiworkhub/runtime/worktrees/<request>/{worktree,home}``) so the
request-scoped grant plan runs unmodified:

(a) C and C++ through CMake's ``MinGW Makefiles`` generator, a serial
    ``mingw32-make`` build and ``ctest``.  Ninja never runs in the container:
    it creates the global ``\\\\.\\pipe\\ninja_pid<pid>`` and an AppContainer may
    only create ``\\\\.\\pipe\\LOCAL\\*`` (measured).  The container refuses a
    row that selects Ninja as ``ninja_named_pipe_appcontainer`` before spawn,
    and since NF-2026-02930 the lane reruns it on the restricted-token rung
    (writable only in the worktree and its own slot).  Before cmake,
    probes (a)-(e) run each compiler through the same lane and, as a baseline,
    on the host.  Measured on this host: an LLVM driver (llvm-mingw's
    ``clang-22.exe``, and the ``gcc.exe`` wrapper that runs it) is created in
    the container but exits 1 with ``<path>: Permission denied`` --
    InitLLVM's ``GetLongPathNameW`` of its own path must list ``C:\\`` to
    expand ``Users``, and the container is denied that (Win32 error 5).  No
    grant short of a volume root's DACL fixes it, so the container refuses
    such a row as ``llvm_long_path_appcontainer`` and the lane reruns it on the
    restricted-token rung; the canary asserts that denial against this run's
    own probe (d) evidence and the fallback build must pass (it skips by name
    when the toolchain under the profile is not operator-registered).  With a
    compiler the container can start, the AppContainer build must pass.
(b) C#: ``dotnet build`` and ``dotnet run`` of a self-checking console project,
    offline, through the lane's prerestore and request-scoped NuGet/CLI home.
(c) A declared build output dir OUTSIDE the worktree -- under the request home
    -- is writable, and its receipt says so; a dir outside every writable
    request path is refused by name instead of failing generically.

Each step records its argv, exit code (and its hex), stdout/stderr tails, the
output-dir receipt and any access-denial line (the missing grant), every
assertion carries that record, and the C/C++ test prints it as one
``NF02670_EVIDENCE`` line whether it passes or fails.  Skips: off Windows, a
needed toolchain executable absent, or this process already inside an
AppContainer (a nested one cannot be made).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import windows_build_env as wbe
from aiworkhub import worker_workspace_appcontainer_cmake as cmake_lane
from aiworkhub.repository_state import PROJECT_MANIFEST_REL, RepositoryManifest

_REPO_ID = "nf02670-canary"
_REQUEST_ID = "q2670"
_ADAPTER_ID = "claude_cli"
_STEP_TIMEOUT_SECONDS = 900
_TAIL_CHARS = 1500
_NINJA_REASON = "ninja_named_pipe_appcontainer"
_LLVM_REASON = wbe.LLVM_LONG_PATH_APPCONTAINER
_DENIAL_MARKERS = (
    "access is denied",
    "permission denied",
    "winerror 5",
    "unable to (re)create",
    "error_access_denied",
)
# Request-scoped and build-steering variables the host lane may carry: the
# canary sets its own request paths and must not inherit a generator, a make
# jobserver or another request's directories.
_SCRUBBED_ENV = frozenset(
    {
        "HOME", "TEMP", "TMP", "TMPDIR", "XDG_DATA_HOME", "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME", "XDG_STATE_HOME", "BUN_TMPDIR", "CODEX_HOME",
        "MAKEFLAGS", "MFLAGS", "GNUMAKEFLAGS", "MAKELEVEL", "CMAKE_GENERATOR",
        "CMAKE_BUILD_PARALLEL_LEVEL", "NUGET_PACKAGES", "DOTNET_CLI_HOME",
    }
)

_C_SOURCE = (
    "#include <stdio.h>\n"
    "static int triangle(int n) { return n <= 0 ? 0 : n + triangle(n - 1); }\n"
    "int main(void) {\n"
    "  if (triangle(10) != 55) return 3;\n"
    '  printf("nf02670-c-ok\\n");\n'
    "  return 0;\n"
    "}\n"
)
_CXX_SOURCE = (
    "#include <iostream>\n#include <numeric>\n#include <string>\n#include <vector>\n"
    "int main() {\n"
    "  std::vector<int> values{1, 2, 3, 4};\n"
    "  if (std::accumulate(values.begin(), values.end(), 0) != 10) return 4;\n"
    '  std::cout << std::string("nf02670-cxx-ok") << std::endl;\n'
    "  return 0;\n"
    "}\n"
)
_CMAKE_LISTS = (
    "cmake_minimum_required(VERSION 3.20)\n"
    "project(nf02670 C CXX)\n"
    "add_executable(c_probe main.c)\n"
    "add_executable(cxx_probe main.cpp)\n"
    "enable_testing()\n"
    "add_test(NAME c_probe COMMAND c_probe)\n"
    "add_test(NAME cxx_probe COMMAND cxx_probe)\n"
)
_CSPROJ = (
    '<Project Sdk="Microsoft.NET.Sdk">\n'
    "  <PropertyGroup>\n"
    "    <OutputType>Exe</OutputType>\n"
    "    <TargetFramework>{tfm}</TargetFramework>\n"
    "    <ImplicitUsings>enable</ImplicitUsings>\n"
    "    <Nullable>enable</Nullable>\n"
    "  </PropertyGroup>\n"
    "</Project>\n"
)
_PROGRAM_CS = (
    "public static class Program\n"
    "{\n"
    "    public static int Main()\n"
    "    {\n"
    "        var total = Enumerable.Range(1, 10).Sum();\n"
    "        if (total != 55) { Console.Error.WriteLine($\"bad total {total}\"); return 5; }\n"
    '        Console.WriteLine("nf02670-csharp-ok");\n'
    "        return 0;\n"
    "    }\n"
    "}\n"
)

_PROBE_TIMEOUT_SECONDS = 300
_PROBE_MARK = "NF02670_PROBE_JSON "
_EVIDENCE_MARK = "NF02670_EVIDENCE "
# Probe (d), written into the worktree and run by the container's Python: it
# creates the real compiler the way the llvm-mingw wrapper does (CreateProcessW),
# under several variants, and prints one marked JSON line.  Every probe is
# guarded, so the report always prints; each child is waited for (bounded),
# terminated if it overruns, and its handles closed.
_SPAWN_PROBE = r'''"""NF-2026-02670 probe (d): create the real compiler from inside the container."""
import ctypes
import functools
import glob
import json
import os
import subprocess
import sys
from ctypes import wintypes as w

MARK = "NF02670_PROBE_JSON "
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
adv = ctypes.WinDLL("advapi32", use_last_error=True)
H = w.HANDLE
VOID = ctypes.c_void_p
INVALID = VOID(-1).value


class SI(ctypes.Structure):
    _fields_ = [
        ("cb", w.DWORD), ("lpReserved", w.LPWSTR), ("lpDesktop", w.LPWSTR),
        ("lpTitle", w.LPWSTR), ("dwX", w.DWORD), ("dwY", w.DWORD), ("dwXSize", w.DWORD),
        ("dwYSize", w.DWORD), ("dwXCountChars", w.DWORD), ("dwYCountChars", w.DWORD),
        ("dwFillAttribute", w.DWORD), ("dwFlags", w.DWORD), ("wShowWindow", w.WORD),
        ("cbReserved2", w.WORD), ("lpReserved2", VOID), ("hStdInput", H),
        ("hStdOutput", H), ("hStdError", H),
    ]


class PI(ctypes.Structure):
    _fields_ = [("hProcess", H), ("hThread", H), ("dwProcessId", w.DWORD), ("dwThreadId", w.DWORD)]


k32.CreateProcessW.argtypes = [w.LPCWSTR, w.LPWSTR, VOID, VOID, w.BOOL, w.DWORD, VOID,
                               w.LPCWSTR, ctypes.POINTER(SI), ctypes.POINTER(PI)]
k32.CreateProcessW.restype = w.BOOL
k32.WaitForSingleObject.argtypes = [H, w.DWORD]
k32.WaitForSingleObject.restype = w.DWORD
k32.GetExitCodeProcess.argtypes = [H, ctypes.POINTER(w.DWORD)]
k32.TerminateProcess.argtypes = [H, w.UINT]
k32.CloseHandle.argtypes = [H]
k32.GetFileAttributesW.argtypes = [w.LPCWSTR]
k32.GetFileAttributesW.restype = w.DWORD
k32.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, VOID, w.DWORD, w.DWORD, H]
k32.CreateFileW.restype = H
k32.LoadLibraryExW.argtypes = [w.LPCWSTR, H, w.DWORD]
k32.LoadLibraryExW.restype = VOID
k32.FreeLibrary.argtypes = [VOID]
k32.GetCurrentProcess.restype = H
k32.IsProcessInJob.argtypes = [H, H, ctypes.POINTER(w.BOOL)]
k32.QueryInformationJobObject.argtypes = [H, ctypes.c_int, VOID, w.DWORD, ctypes.POINTER(w.DWORD)]
k32.GetProcessMitigationPolicy.argtypes = [H, ctypes.c_int, VOID, ctypes.c_size_t]
k32.GetConsoleCP.restype = w.UINT
k32.GetLongPathNameW.argtypes = [w.LPCWSTR, w.LPWSTR, w.DWORD]
k32.GetLongPathNameW.restype = w.DWORD
k32.FindFirstFileW.argtypes = [w.LPCWSTR, VOID]
k32.FindFirstFileW.restype = H
k32.FindClose.argtypes = [H]
adv.OpenProcessToken.argtypes = [H, w.DWORD, ctypes.POINTER(H)]
adv.GetTokenInformation.argtypes = [H, ctypes.c_int, VOID, w.DWORD, ctypes.POINTER(w.DWORD)]


def guarded(probe, *args):
    try:
        return probe(*args)
    except Exception as exc:  # recorded, never fatal: the report must print
        return {"exception": f"{type(exc).__name__}: {exc}"}


def attributes(path):
    value = k32.GetFileAttributesW(path)
    if value == 0xFFFFFFFF:
        return {"error": ctypes.get_last_error()}
    return {"attributes": hex(value)}


def open_image(path):
    # GENERIC_READ | FILE_EXECUTE, shared as CreateProcess opens an image.
    handle = k32.CreateFileW(path, 0x80000000 | 0x20, 0x1 | 0x4, None, 3, 0, None)
    if not handle or handle == INVALID:
        return {"error": ctypes.get_last_error()}
    k32.CloseHandle(handle)
    return {"ok": True}


def map_image(path, flags):
    module = k32.LoadLibraryExW(path, None, flags)
    if not module:
        return {"error": ctypes.get_last_error()}
    k32.FreeLibrary(module)
    return {"ok": True}


def spawn(app, argv, inherit, flags, env):
    startup = SI()
    startup.cb = ctypes.sizeof(SI)
    info = PI()
    line = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
    block = None
    if env is not None:
        text = "".join(f"{key}={value}\0" for key, value in env.items()) + "\0"
        block = ctypes.create_unicode_buffer(text, len(text) + 1)
        flags |= 0x400  # CREATE_UNICODE_ENVIRONMENT
    ok = k32.CreateProcessW(app, line, None, None, inherit, flags, block, None,
                            ctypes.byref(startup), ctypes.byref(info))
    if not ok:
        return {"created": False, "error": ctypes.get_last_error()}
    try:
        waited = k32.WaitForSingleObject(info.hProcess, 60000)
        if waited != 0:
            k32.TerminateProcess(info.hProcess, 1)
            k32.WaitForSingleObject(info.hProcess, 5000)
        code = w.DWORD()
        k32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
        return {"created": True, "waited": waited, "exit": f"0x{code.value:08X}"}
    finally:
        k32.CloseHandle(info.hThread)
        k32.CloseHandle(info.hProcess)


def token_state():
    token = H()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x8, ctypes.byref(token)):
        return {"error": ctypes.get_last_error()}
    state = {}
    try:
        for name, info_class in (("is_appcontainer", 29), ("is_restricted", 40),
                                 ("child_process_flags", 45), ("is_lpac", 46)):
            value = w.DWORD()
            size = w.DWORD()
            if adv.GetTokenInformation(token, info_class, ctypes.byref(value), 4,
                                       ctypes.byref(size)):
                state[name] = value.value
            else:
                state[name] = {"error": ctypes.get_last_error()}
        label = ctypes.create_string_buffer(256)
        size = w.DWORD()
        if adv.GetTokenInformation(token, 25, label, 256, ctypes.byref(size)):
            sid = ctypes.cast(label, ctypes.POINTER(VOID))[0]
            count = ctypes.c_ubyte.from_address(sid + 1).value
            rid = ctypes.c_uint32.from_address(sid + 8 + 4 * (count - 1)).value
            state["integrity_rid"] = hex(rid)
        else:
            state["integrity_rid"] = {"error": ctypes.get_last_error()}
    finally:
        k32.CloseHandle(token)
    return state


def job_state():
    in_job = w.BOOL()
    state = {}
    if k32.IsProcessInJob(k32.GetCurrentProcess(), None, ctypes.byref(in_job)):
        state["in_job"] = bool(in_job.value)
    else:
        state["in_job"] = {"error": ctypes.get_last_error()}
    # Exact x64 sizes: extended limits 144, UI restrictions 4, accounting 48.
    for name, info_class, size, offset in (("limit_flags", 9, 144, 16),
                                           ("ui_restrictions", 4, 4, 0),
                                           ("active_processes", 1, 48, 40)):
        buffer = ctypes.create_string_buffer(size)
        if k32.QueryInformationJobObject(None, info_class, buffer, size, None):
            state[name] = hex(ctypes.c_uint32.from_buffer(buffer, offset).value)
        else:
            state[name] = {"error": ctypes.get_last_error()}
    return state


def long_path(path):
    # What LLVM's InitLLVM does on Windows (GetExecutableName): expand the
    # module path, which lists every ancestor directory for each component.
    buffer = ctypes.create_unicode_buffer(1024)
    length = k32.GetLongPathNameW(path, buffer, 1024)
    if not length:
        return {"error": ctypes.get_last_error()}
    return {"ok": True}


def find_first(path):
    data = ctypes.create_string_buffer(1024)  # WIN32_FIND_DATAW is 592 bytes
    handle = k32.FindFirstFileW(path, data)
    if not handle or handle == INVALID:
        return {"error": ctypes.get_last_error()}
    k32.FindClose(handle)
    return {"ok": True}


def ancestors(path):
    chain = []
    current = path
    while os.path.dirname(current) != current:
        chain.append(current)
        current = os.path.dirname(current)
    return list(reversed(chain))


def mitigations():
    buffer = ctypes.create_string_buffer(16)
    state = {}
    for name, policy in (("dynamic_code", 2), ("cfg", 7), ("signature", 8), ("image_load", 10),
                         ("child_process", 13), ("redirection_trust", 16)):
        ctypes.memset(buffer, 0, 16)
        if k32.GetProcessMitigationPolicy(k32.GetCurrentProcess(), policy, buffer, 4):
            state[name] = hex(ctypes.c_uint32.from_buffer(buffer).value)
        else:
            state[name] = {"error": ctypes.get_last_error()}
    return state


def main():
    bin_dir, compiler = sys.argv[1], sys.argv[2]
    stem = compiler[:-4] if compiler.lower().endswith(".exe") else compiler
    gcc = os.path.join(bin_dir, "gcc.exe")
    system_root = os.environ.get("SystemRoot") or "C:" + os.sep + "Windows"
    hostname = os.path.join(system_root, "System32", "hostname.exe")
    report = {
        "python": sys.executable,
        "cwd": os.getcwd(),
        "cwd_len": len(os.getcwd()),
        "env_count": len(os.environ),
        "path_len": len(os.environ.get("PATH", "")),
        "console_cp": guarded(k32.GetConsoleCP),
        "token": guarded(token_state),
        "job": guarded(job_state),
        "mitigations": guarded(mitigations),
        "attributes": {
            os.path.basename(path) or path: guarded(attributes, path)
            for path in (bin_dir, stem, stem + ".com", stem + ".exe", gcc)
        },
        "open_image": {os.path.basename(p): guarded(open_image, p) for p in (compiler, gcc)},
        # LOAD_LIBRARY_AS_IMAGE_RESOURCE: an image section, nothing runs.
        "map_resource": {os.path.basename(p): guarded(map_image, p, 0x20) for p in (compiler, gcc)},
        "long_path": guarded(long_path, compiler),
        # Each component looked up in its parent: a denial names the ancestor
        # the container cannot list.
        "find_first": {path: guarded(find_first, path) for path in ancestors(compiler)},
    }
    dlls = sorted({
        path
        for pattern in ("libLLVM*.dll", "libclang-cpp*.dll", "libc++.dll", "libunwind.dll")
        for path in glob.glob(os.path.join(bin_dir, pattern))
    })[:8]
    # DONT_RESOLVE_DLL_REFERENCES: the compiler's imports mapped as executable images.
    report["map_dll"] = {os.path.basename(p): guarded(map_image, p, 0x1) for p in dlls}
    minimal = {"SystemRoot": system_root, "PATH": bin_dir}
    version = [compiler, "--version"]
    variants = (
        ("compiler", compiler, version, False, 0, None),
        ("compiler_inherit_handles", compiler, version, True, 0, None),
        ("compiler_no_window", compiler, version, False, 0x08000000, None),
        ("compiler_detached", compiler, version, False, 0x8, None),
        ("compiler_minimal_env", compiler, version, False, 0, minimal),
        ("compiler_command_line_only", None, version, False, 0, None),
        ("compiler_extensionless_command_line", None, [stem, "--version"], False, 0, None),
        ("wrapper_gcc", gcc, [gcc, "--version"], False, 0, None),
        ("wrapper_gcc_inherit_handles", gcc, [gcc, "--version"], True, 0, None),
        ("system_hostname", hostname, [hostname], False, 0, None),
    )
    report["spawn"] = {
        name: guarded(functools.partial(spawn, app, argv, inherit, flags, env))
        for name, app, argv, inherit, flags, env in variants
    }
    # The compiler's own words, beside a control whose path GetLongPathNameW
    # can expand here (VS's clang-cl under Program Files), when one exists.
    program_files = os.environ.get("ProgramFiles") or "C:" + os.sep + "Program Files"
    controls = sorted(glob.glob(os.path.join(
        program_files, "Microsoft Visual Studio", "*", "*", "VC", "Tools", "Llvm", "x64",
        "bin", "clang-cl.exe",
    )))[:1]
    report["control_long_path"] = {p: guarded(long_path, p) for p in controls}
    report["runs"] = {
        "compiler_version": guarded(run, [compiler, "--version"]),
        **{"control_clang_cl_version": guarded(run, [p, "--version"]) for p in controls},
    }
    return report


def run(argv):
    done = subprocess.run(argv, capture_output=True, text=True, errors="replace",
                          stdin=subprocess.DEVNULL, timeout=120, check=False)
    return {"exit": f"0x{done.returncode & 0xFFFFFFFF:08X}",
            "stdout_tail": done.stdout[-300:], "stderr_tail": done.stderr[-300:]}


if __name__ == "__main__":
    print(MARK + json.dumps(guarded(main), sort_keys=True), flush=True)
'''


# ---------------------------------------------------------------------------
# skips: exactly the three the card allows
# ---------------------------------------------------------------------------


def _require_live(*tools: str) -> dict[str, str]:
    """The resolved ``tools``, or a skip naming exactly why the canary cannot run."""
    if sys.platform != "win32":
        pytest.skip("not_windows: the AppContainer canary needs a Windows host")
    from aiworkhub import windows_appcontainer as wac

    if wac.current_process_is_appcontainer():
        pytest.skip(
            "nested_appcontainer: this process already runs inside an AppContainer "
            "and a nested AppContainer cannot be created; the host lane runs it"
        )
    resolved = {tool: shutil.which(tool) for tool in tools}
    missing = sorted(tool for tool, path in resolved.items() if not path)
    if missing:
        pytest.skip(f"toolchain_absent:{','.join(missing)}")
    # Real paths: a WinGet ``Links`` symlink or similar would make cmake cache
    # a path whose target the toolchain grant names differently.
    return {tool: os.path.realpath(str(path)) for tool, path in resolved.items()}


# ---------------------------------------------------------------------------
# the request: a sandbox-shaped tree the production grant plan accepts
# ---------------------------------------------------------------------------


@pytest.fixture
def short_root(tmp_path_factory) -> Any:
    """A private, shallow directory for one live canary, removed afterwards.

    CMake's try_compile tree nests ~80 characters below a build dir, and a
    validation lane's pytest basetemp is already ~155 deep (measured in the
    worker lane), which pushes GNU make's makefile reads past MAX_PATH.  A
    production request lives ~80 deep, so the fixture is kept that shallow:
    whichever of the basetemp and the process temp dir is shorter.
    """
    # Real paths: an 8.3 temp spelling would read as a link to the grant checks.
    parents = [
        Path(os.path.realpath(str(tmp_path_factory.getbasetemp()))),
        Path(os.path.realpath(tempfile.gettempdir())),
    ]
    parent = min(parents, key=lambda candidate: len(str(candidate)))
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="n2670", dir=str(parent))))
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _request(root: Path) -> SimpleNamespace:
    """A canonical repo with a real manifest, and one request's worktree/home.

    The production shape: ``<repo>/.aiworkhub/runtime/worktrees/<request>``
    holding only ``worktree`` and ``home``, with temp inside the home.
    """
    from aiworkhub import worker_workspace

    repo = root
    manifest = repo / PROJECT_MANIFEST_REL
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        json.dumps(
            RepositoryManifest(
                repo_id=_REPO_ID, repo_name="nf02670", created_at="2026-12-14T00:00:00+00:00"
            ).to_json()
        ),
        encoding="utf-8",
    )
    request = repo / ".aiworkhub" / "runtime" / "worktrees" / _REQUEST_ID
    worktree, home = request / "worktree", request / "home"
    temp = home / "t"
    worktree.mkdir(parents=True)
    temp.mkdir(parents=True)
    from aiworkhub import windows_appcontainer as wac

    # Every key the grant plan reads as a request path (request_scoped_grants)
    # is the request's own: the host lane's USERPROFILE names the coordinator's
    # request home, and granting it was refused as a protected tree (its
    # LOCALAPPDATA lives beneath).  HOMEDRIVE/HOMEPATH follow USERPROFILE, as
    # in worker_workspace.sanitized_env.
    scrubbed = {
        *_SCRUBBED_ENV,
        *(key.upper() for key in wac._REQUEST_SCOPED_ENV_KEYS),
        "HOMEDRIVE",
        "HOMEPATH",
        worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV.upper(),
    }
    env = {key: value for key, value in os.environ.items() if key.upper() not in scrubbed}
    drive, tail = os.path.splitdrive(str(home))
    env.update(
        HOME=str(home), USERPROFILE=str(home), HOMEDRIVE=drive, HOMEPATH=tail or "\\",
        TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp),
    )
    workspace = SimpleNamespace(
        repo=repo, path=worktree, home=home, request_id=_REQUEST_ID, allowed_writes=()
    )
    return SimpleNamespace(
        repo=repo, worktree=worktree, home=home, temp=temp, env=env,
        workspace=workspace, records=[{"fixture_root": str(root), "depth": len(str(root))}],
    )


def _tail(text: str) -> str:
    return (text or "")[-_TAIL_CHARS:]


def _denial(text: str) -> str | None:
    """The first access-denial line: the evidence of a missing grant."""
    for line in (text or "").splitlines():
        folded = line.casefold()
        if any(marker in folded for marker in _DENIAL_MARKERS):
            return line.strip()[:300]
    return None


def _step(request: SimpleNamespace, label: str, argv: list[str], cwd: Path) -> dict[str, Any]:
    """Run one row through the production AppContainer lane and record it."""
    from aiworkhub import worker_workspace

    record: dict[str, Any] = {"step": label, "argv": list(argv), "cwd": str(cwd)}
    try:
        completed = worker_workspace._run_appcontainer_validation(
            list(argv),
            workspace=request.workspace,
            adapter_id=_ADAPTER_ID,
            cwd=cwd,
            env=dict(request.env),
            timeout_seconds=_STEP_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        record.update(
            returncode=None,
            refusal=f"timeout_after_{_STEP_TIMEOUT_SECONDS}s",
            stdout_tail=_tail(str(exc.output or "")),
            stderr_tail=_tail(str(exc.stderr or "")),
        )
    except OSError as exc:
        record.update(returncode=None, refusal=_tail(str(exc)), missing_grant=_denial(str(exc)))
    else:
        fields = getattr(completed, "appcontainer_record_fields", None) or {}
        record.update(
            returncode=completed.returncode,
            returncode_hex=_returncode_hex(completed.returncode),
            stdout_tail=_tail(completed.stdout),
            stderr_tail=_tail(completed.stderr),
            output_dir=fields.get("validation_output_dir"),
            missing_grant=_denial(f"{completed.stdout}\n{completed.stderr}"),
            # NF-2026-02930: the rung that ran the row and what triggered it.
            sandbox_rung=fields.get("sandbox_rung"),
            sandbox_rung_trigger=fields.get("sandbox_rung_trigger"),
            restricted_token=fields.get("restricted_token"),
        )
        payload = _probe_payload(completed.stdout)
        if payload is not None:
            record["probe"] = payload
    # What the production plan grants this row (install root, tool), and the
    # on-disk facts of a denied path, so a host-lane failure names its cause.
    record["native_grant_plan"] = [
        list(pair) for pair in wbe.native_toolchain_roots(argv, request.env, cwd)
    ]
    if record.get("missing_grant"):
        record["denied_path"] = _denied_path_facts(str(record["missing_grant"]))
    request.records.append(record)
    return record


def _denied_path_facts(line: str) -> dict[str, Any]:
    """lstat facts for the path a ``<path>: Permission denied`` line names."""
    named = line.rsplit(": ", 1)[0].strip().strip("'\"")
    for candidate in (named, f"{named}.exe"):
        try:
            info = os.lstat(candidate)
        except (OSError, ValueError):
            continue
        attributes = int(getattr(info, "st_file_attributes", 0))
        return {
            "path": candidate,
            "attributes": hex(attributes),
            "reparse_point": bool(attributes & 0x400),
            "realpath": os.path.realpath(candidate),
            "size": info.st_size,
        }
    return {"path": named, "exists": False}


def _evidence(request: SimpleNamespace) -> str:
    return json.dumps(request.records, indent=1)


def _emit_evidence(request: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    """One marked JSON line in the host log whether the test passes or fails:
    ``pytest -q`` drops a passing test's captured output."""
    with capsys.disabled():
        print(f"\n{_EVIDENCE_MARK}{json.dumps(request.records, sort_keys=True)}", flush=True)


def _assert_ok(request: SimpleNamespace, record: dict[str, Any]) -> None:
    assert record.get("returncode") == 0, _evidence(request)


def _returncode_hex(returncode: int | None) -> str | None:
    """``0xC0000022``-style: an NTSTATUS exit tells a loader denial from a tool error."""
    return None if returncode is None else f"0x{returncode & 0xFFFFFFFF:08X}"


def _probe_payload(text: str | None) -> Any:
    """The spawn probe's JSON report: the last marked line of its stdout."""
    for line in reversed((text or "").splitlines()):
        if line.startswith(_PROBE_MARK):
            try:
                return json.loads(line[len(_PROBE_MARK):])
            except ValueError as exc:
                return {"unparsable": str(exc), "line": line[:300]}
    return None


def _host_step(
    request: SimpleNamespace, label: str, argv: list[str], cwd: Path
) -> dict[str, Any]:
    """The same argv on the host, outside any container: the baseline record."""
    record: dict[str, Any] = {"step": f"host_baseline:{label}", "argv": list(argv)}
    try:
        completed = subprocess.run(
            argv,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=_PROBE_TIMEOUT_SECONDS,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        record.update(returncode=None, refusal=_tail(f"{type(exc).__name__}: {exc}"))
    else:
        record.update(
            returncode=completed.returncode,
            returncode_hex=_returncode_hex(completed.returncode),
            stdout_tail=_tail(completed.stdout),
            stderr_tail=_tail(completed.stderr),
        )
        payload = _probe_payload(completed.stdout)
        if payload is not None:
            record["probe"] = payload
    request.records.append(record)
    return record


def _native_probes(request: SimpleNamespace, tools: dict[str, str], c_source: Path) -> None:
    """Probes (a)-(e), each in the container and then, as a baseline, on the host.

    The llvm-mingw ``gcc.exe``/``clang.exe`` are clang-target-wrappers that
    spawn the real ``bin\\clang-<N>.exe``; in the container that spawn printed
    ``clang-22: Permission denied``.  (a) runs the real compiler as the
    container lane's own child; (b) and (c) run the wrappers; (d) creates the
    real compiler from a helper inside the container with ``CreateProcessW``
    under several handle/flag/environment variants, recording each
    ``GetLastError`` and the helper's token, job and mitigation state; (e)
    compiles one file through the wrapper with no build system in between.
    Nothing here asserts: the build steps after it carry this record.
    """
    bin_dir = Path(tools["gcc"]).parent
    compilers = sorted(bin_dir.glob("clang-[0-9]*.exe"))
    real = str(compilers[-1]) if compilers else None
    request.records.append(
        {
            "step": "probe_toolchain",
            "bin": str(bin_dir),
            "real_compiler": real,
            "candidates": [path.name for path in compilers],
        }
    )
    helper = request.worktree / "nf02670_spawn_probe.py"
    helper.write_text(_SPAWN_PROBE, encoding="utf-8")
    rows: list[tuple[str, list[str]]] = []
    if real:
        rows.append(("probe_a_real_compiler_version", [real, "--version"]))
    rows.append(("probe_b_gcc_version", [tools["gcc"], "--version"]))
    clang = bin_dir / "clang.exe"
    if clang.is_file():
        rows.append(("probe_c_clang_version", [str(clang), "--version"]))
    if real:
        rows.append(
            ("probe_d_createprocess", [sys.executable, str(helper), str(bin_dir), real])
        )
    obj = request.temp / "probe.o"
    rows.append(("probe_e_gcc_compile", [tools["gcc"], "-c", str(c_source), "-o", str(obj)]))
    for label, argv in rows:
        _step(request, label, argv, request.worktree)
        _host_step(request, label, argv, request.worktree)


def _record_probe(request: SimpleNamespace, step: str) -> dict[str, Any]:
    found = next((r.get("probe") for r in request.records if r.get("step") == step), None)
    assert isinstance(found, dict), _evidence(request)
    return found


def _assert_llvm_container_denial_is_measured(request: SimpleNamespace) -> None:
    """Why an LLVM row leaves the container stands on this run's own evidence.

    Probe (d) (a python head, so it still runs IN the container) created the
    real compiler there, which exited 1, and ``GetLongPathNameW`` of its path
    failed with ERROR_ACCESS_DENIED (5) -- what InitLLVM calls first -- while
    on the host the same expansion succeeds.  That is the denial the
    ``llvm_long_path_appcontainer`` refusal names and the reason the row runs
    on the restricted-token rung instead (NF-2026-02930).
    """
    inside = _record_probe(request, "probe_d_createprocess")
    assert inside.get("long_path") == {"error": 5}, _evidence(request)
    spawned = (inside.get("spawn") or {}).get("compiler") or {}
    assert spawned.get("created") is True, _evidence(request)
    assert spawned.get("exit") == "0x00000001", _evidence(request)
    # The compiler's own words in the container: InitLLVM's banner, argv0 first.
    ran = (inside.get("runs") or {}).get("compiler_version") or {}
    assert "permission denied" in str(ran.get("stderr_tail")).casefold(), _evidence(request)
    # Control (measured in the worker sandbox: exit 0): an LLVM driver whose
    # path the container CAN expand runs, so the path is the cause.
    control = (inside.get("runs") or {}).get("control_clang_cl_version")
    if control is not None:
        assert control.get("exit") == "0x00000000", _evidence(request)
    outside = _record_probe(request, "host_baseline:probe_d_createprocess")
    assert outside.get("long_path") == {"ok": True}, _evidence(request)


# ---------------------------------------------------------------------------
# NF-2026-02930: rows the AppContainer refuses run on the restricted-token rung
# ---------------------------------------------------------------------------

_RUNG_RESTRICTED_TOKEN = "restricted_token"


def _within(path: str | Path, root: str | Path) -> bool:
    key = os.path.normcase(os.path.normpath(os.path.abspath(str(path))))
    base = os.path.normcase(os.path.normpath(os.path.abspath(str(root))))
    return key == base or key.startswith(base.rstrip("\\/") + os.sep)


def _restricted_token_unreadable(tool: str) -> str | None:
    """The named skip when the restricted-token rung cannot read ``tool``.

    The rung reads only where the world groups can read, plus the
    operator-registered toolchain roots (``.aiworkhub/config/toolchains.json``):
    a tool under the user profile and outside every registered root is
    unreadable there, so the row would fail for want of registration, not
    because the rung is wrong.  A registry that cannot be read raises.
    """
    from aiworkhub import windows_restricted_token as wrt

    real = os.path.realpath(tool)
    profile = wrt._native_build_profile()
    if not profile or not _within(real, profile):
        return None
    if any(_within(real, root) for root in wrt._registered_toolchain_directories()):
        return None
    return f"nf02930_live_canary_skipped:unregistered_profile_toolchain:{Path(real).name}"


def _files_outside_worktree(request: SimpleNamespace) -> set[str]:
    """Every file under the fixture repo outside the worktree and the lane's TEMP.

    The restricted-token rung may write only the worktree and its own slot
    (removed when the row ends); the request TEMP is the AppContainer lane's
    host-side scratch, never granted to the rung (its TEMP is the slot's).
    """
    return {
        str(path)
        for path in request.repo.rglob("*")
        if path.is_file()
        and not _within(path, request.worktree)
        and not _within(path, request.temp)
    }


def _assert_restricted_token_row(
    request: SimpleNamespace, record: dict[str, Any], trigger: str
) -> None:
    """The row ran on the restricted-token rung for ``trigger``, cleanly and confined."""
    assert record.get("sandbox_rung") == _RUNG_RESTRICTED_TOKEN, _evidence(request)
    assert record.get("sandbox_rung_trigger") == trigger, _evidence(request)
    assert "access is denied" not in (
        f"{record.get('stdout_tail')}\n{record.get('stderr_tail')}".casefold()
    ), _evidence(request)
    assert record.get("missing_grant") is None, _evidence(request)
    _assert_ok(request, record)
    rung = record.get("restricted_token") or {}
    assert rung.get("network_capability_sids") == [], _evidence(request)
    writes = [g.get("path") for g in rung.get("grants") or [] if g.get("access") == "modify"]
    assert writes and all(_within(str(p), request.worktree) for p in writes), _evidence(request)
    slot_root = str(rung.get("slot_root") or "")
    assert slot_root and _within(slot_root, request.repo), _evidence(request)
    assert not Path(slot_root).exists(), _evidence(request)


# ---------------------------------------------------------------------------
# (a) C and C++: cmake (MinGW Makefiles) + serial mingw32-make + ctest
# ---------------------------------------------------------------------------


def test_c_and_cxx_cmake_build_and_ctest_run_inside_the_appcontainer(
    short_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tools = _require_live("cmake", "ctest", "gcc", "g++", "mingw32-make")
    request = _request(short_root)
    try:
        _build_c_and_cxx(request, tools)
    finally:
        # Pass or fail, the host log carries every probe and step.
        _emit_evidence(request, capsys)


def _build_c_and_cxx(request: SimpleNamespace, tools: dict[str, str]) -> None:
    source = request.worktree / "n"
    source.mkdir()
    (source / "CMakeLists.txt").write_text(_CMAKE_LISTS, encoding="utf-8")
    (source / "main.c").write_text(_C_SOURCE, encoding="utf-8")
    (source / "main.cpp").write_text(_CXX_SOURCE, encoding="utf-8")
    # The compiler probes run first, through the same request, env and lane,
    # and never assert: the build's own assertions below carry their record.
    _native_probes(request, tools, source / "main.c")
    # The measured rung, never a guess: probe (a) ran the real LLVM driver
    # beside this gcc through the same lane (an LLVM-named head always meets
    # the container's long-path check; the wrapper shares its bin dir and so
    # its unlistable ancestor), else probe (b) ran gcc itself.
    steps = {r.get("step"): r for r in request.records}
    probe = steps.get("probe_a_real_compiler_version") or steps["probe_b_gcc_version"]
    if probe.get("sandbox_rung") == _RUNG_RESTRICTED_TOKEN or (
        "windows_restricted_token_validation_launch_failed" in str(probe.get("refusal") or "")
    ):
        _build_c_and_cxx_on_restricted_token_rung(request, tools, source, probe)
        return
    # (c) the declared output dir lies OUTSIDE the worktree, under the request home.
    build = request.home / "o" / "n"

    configured = _step(
        request,
        "cmake_configure",
        [
            tools["cmake"], "-S", str(source), "-B", str(build), "-G", "MinGW Makefiles",
            f"-DCMAKE_MAKE_PROGRAM={tools['mingw32-make']}",
            f"-DCMAKE_C_COMPILER={tools['gcc']}",
            f"-DCMAKE_CXX_COMPILER={tools['g++']}",
            "-DCMAKE_BUILD_TYPE=Release",
        ],
        request.worktree,
    )
    # A configure that fell back while its probe ran in the container is a
    # mis-keyed branch, named as such rather than as a bare exit code.
    assert configured.get("sandbox_rung") != _RUNG_RESTRICTED_TOKEN, _evidence(request)
    _assert_ok(request, configured)
    receipt = configured.get("output_dir") or {}
    assert receipt.get("granted") is True, _evidence(request)
    assert receipt.get("scope") == cmake_lane.SCOPE_REQUEST_HOME, _evidence(request)

    built = _step(request, "cmake_build", [tools["cmake"], "--build", str(build)], request.worktree)
    _assert_ok(request, built)
    for name in ("c_probe.exe", "cxx_probe.exe"):
        assert (build / name).is_file(), _evidence(request)

    tested = _step(
        request,
        "ctest",
        [tools["ctest"], "--test-dir", str(build), "--output-on-failure"],
        request.worktree,
    )
    _assert_ok(request, tested)
    assert "c_probe" in tested["stdout_tail"] and "cxx_probe" in tested["stdout_tail"], (
        _evidence(request)
    )


def _build_c_and_cxx_on_restricted_token_rung(
    request: SimpleNamespace, tools: dict[str, str], source: Path, probe: dict[str, Any]
) -> None:
    """NF-2026-02930: an LLVM driver the container cannot start builds on the fallback.

    The AppContainer refuses the row as ``llvm_long_path_appcontainer`` (the
    denial probe (d) measured in the container), and the lane reruns it on
    the restricted-token rung, which writes only the worktree and its own
    slot -- so the build dir is inside the worktree, not the request home, and
    the AppContainer-only output-dir receipt does not apply.  ctest is not a
    refused row (it runs in the container) and a fallback-built binary's run
    is the nf02930 live canary's; here the configure and build must pass.
    An unregistered toolchain under the profile is skipped by name first: the
    rung cannot read it, so its launch failure would name registration, not
    the rung.
    """
    for tool in ("gcc", "g++", "mingw32-make"):
        unreadable = _restricted_token_unreadable(tools[tool])
        if unreadable is not None:
            pytest.skip(unreadable)
    assert "windows_restricted_token_validation_launch_failed" not in str(
        probe.get("refusal") or ""
    ), _evidence(request)
    if any(r.get("step") == "probe_d_createprocess" for r in request.records):
        _assert_llvm_container_denial_is_measured(request)
    build = request.worktree / "b"
    before = _files_outside_worktree(request)

    configured = _step(
        request,
        "cmake_configure_restricted_token",
        [
            tools["cmake"], "-S", str(source), "-B", str(build), "-G", "MinGW Makefiles",
            f"-DCMAKE_MAKE_PROGRAM={tools['mingw32-make']}",
            f"-DCMAKE_C_COMPILER={tools['gcc']}",
            f"-DCMAKE_CXX_COMPILER={tools['g++']}",
            "-DCMAKE_BUILD_TYPE=Release",
        ],
        request.worktree,
    )
    _assert_restricted_token_row(request, configured, _LLVM_REASON)
    built = _step(
        request,
        "cmake_build_restricted_token",
        [tools["cmake"], "--build", str(build)],
        request.worktree,
    )
    _assert_restricted_token_row(request, built, _LLVM_REASON)
    for name in ("c_probe.exe", "cxx_probe.exe"):
        assert (build / name).is_file(), _evidence(request)
    assert _files_outside_worktree(request) == before, _evidence(request)


_NINJA_LISTS = (
    "cmake_minimum_required(VERSION 3.20)\n"
    "project(nf02930 NONE)\n"
    "add_custom_target(nf02930_touch ALL COMMAND ${CMAKE_COMMAND} -E touch nf02930_ninja_ok.txt)\n"
)


def test_a_ninja_row_the_appcontainer_refuses_runs_on_the_restricted_token_rung(
    short_root: Path,
) -> None:
    """NF-2026-02930: a Ninja row is refused by the container and run on the fallback.

    No compiler is involved (``project(... NONE)``), so only cmake and ninja
    must be readable by the rung; the build runs ninja itself, which is what
    dies on ``CreateNamedPipe`` in the container.  The build dir is inside the
    worktree, the rung's one writable tree, and nothing else is written.
    """
    tools = _require_live("cmake", "ninja")
    for tool in ("cmake", "ninja"):
        unreadable = _restricted_token_unreadable(tools[tool])
        if unreadable is not None:
            pytest.skip(unreadable)
    request = _request(short_root)
    source = request.worktree / "n"
    source.mkdir()
    (source / "CMakeLists.txt").write_text(_NINJA_LISTS, encoding="utf-8")
    build = request.worktree / "k"
    before = _files_outside_worktree(request)

    configured = _step(
        request,
        "cmake_configure_ninja",
        [
            tools["cmake"], "-S", str(source), "-B", str(build), "-G", "Ninja",
            f"-DCMAKE_MAKE_PROGRAM={tools['ninja']}",
        ],
        request.worktree,
    )
    _assert_restricted_token_row(request, configured, _NINJA_REASON)
    assert (build / "CMakeCache.txt").is_file(), _evidence(request)

    built = _step(
        request, "cmake_build_ninja", [tools["cmake"], "--build", str(build)], request.worktree
    )
    _assert_restricted_token_row(request, built, _NINJA_REASON)
    assert (build / "nf02930_ninja_ok.txt").is_file(), _evidence(request)
    assert _files_outside_worktree(request) == before, _evidence(request)


# ---------------------------------------------------------------------------
# (b) C#: dotnet build + dotnet run, offline, through the prerestore
# ---------------------------------------------------------------------------


def _dotnet_target_framework(dotnet: str) -> str:
    completed = subprocess.run(
        [dotnet, "--version"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=120,
        check=False,
        shell=False,
    )
    major = (completed.stdout or "").strip().split(".", 1)[0]
    assert completed.returncode == 0 and major.isdigit(), (
        f"dotnet --version: rc={completed.returncode} stdout={completed.stdout!r} "
        f"stderr={_tail(completed.stderr)!r}"
    )
    return f"net{major}.0"


def test_csharp_dotnet_build_and_run_offline_inside_the_appcontainer(short_root: Path) -> None:
    tools = _require_live("dotnet")
    request = _request(short_root)
    project_dir = request.worktree / "cs"
    project_dir.mkdir()
    project = project_dir / "Probe.csproj"
    project.write_text(
        _CSPROJ.format(tfm=_dotnet_target_framework(tools["dotnet"])), encoding="utf-8"
    )
    (project_dir / "Program.cs").write_text(_PROGRAM_CS, encoding="utf-8")

    built = _step(request, "dotnet_build", [tools["dotnet"], "build", str(project)], project_dir)
    _assert_ok(request, built)

    ran = _step(
        request, "dotnet_run", [tools["dotnet"], "run", "--project", str(project)], project_dir
    )
    _assert_ok(request, ran)
    assert "nf02670-csharp-ok" in ran["stdout_tail"], _evidence(request)
    # obj/bin never landed in the read-only worktree: they went to the request home.
    assert not (project_dir / "obj").exists() and not (project_dir / "bin").exists(), (
        _evidence(request)
    )


# ---------------------------------------------------------------------------
# pure decisions, provable on any host
# ---------------------------------------------------------------------------


def _lane_request(tmp_path: Path) -> SimpleNamespace:
    request = tmp_path / ".aiworkhub" / "runtime" / "worktrees" / _REQUEST_ID
    worktree, home = request / "worktree", request / "home"
    worktree.mkdir(parents=True)
    home.mkdir()
    return SimpleNamespace(path=worktree, home=home, allowed_writes=())


def test_an_output_dir_under_the_request_home_is_granted_with_a_receipt(tmp_path: Path) -> None:
    workspace = _lane_request(tmp_path)
    target = workspace.home / "o" / "n"
    lane = cmake_lane.appcontainer_output_dir_lane(
        ["cmake", "-S", "n", "-B", str(target)], workspace=workspace, cwd=workspace.path
    )
    assert target.is_dir()
    assert [(grant.path, grant.access, grant.persistent) for grant in lane.grants] == [
        (str(target), "modify", False)
    ]
    assert lane.receipt == {
        "path": str(target),
        "granted": True,
        "reason": None,
        "scope": cmake_lane.SCOPE_REQUEST_HOME,
    }


def test_an_output_dir_outside_every_writable_request_path_is_refused_by_name(
    tmp_path: Path,
) -> None:
    workspace = _lane_request(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    lane = cmake_lane.appcontainer_output_dir_lane(
        ["cmake", "-S", "n", "-B", str(elsewhere)], workspace=workspace, cwd=workspace.path
    )
    assert lane.grants == ()
    assert lane.receipt == {
        "path": None,
        "granted": False,
        "reason": f"{cmake_lane.RECEIPT_REASON_PREFIX}:{cmake_lane.REASON_OUTSIDE}",
    }
    assert not elsewhere.exists()


def test_a_home_dir_reached_through_dotdot_or_the_home_itself_is_not_home_scoped(
    tmp_path: Path,
) -> None:
    workspace = _lane_request(tmp_path)
    for target in (workspace.home, workspace.home / ".." / "x"):
        lane = cmake_lane.appcontainer_output_dir_lane(
            ["cmake", "-B", str(target)], workspace=workspace, cwd=workspace.path
        )
        assert lane.grants == (), target
        assert lane.receipt is not None and lane.receipt["granted"] is False, target


def _cache(directory: Path, generator: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "CMakeCache.txt").write_text(
        "# This is the CMakeCache file.\n"
        f"CMAKE_GENERATOR:INTERNAL={generator}\n"
        "CMAKE_BUILD_TYPE:STRING=Release\n",
        encoding="utf-8",
    )
    return directory


@pytest.mark.parametrize(
    ("argv", "env", "selected"),
    [
        (["cmake", "-S", ".", "-B", "b", "-G", "Ninja"], {}, "argv"),
        (["cmake", "-S", ".", "-B", "b", "-GNinja"], {}, "argv"),
        (["C:\\cmake\\bin\\cmake.exe", "-B", "b", "-G", "Ninja Multi-Config"], {}, "argv"),
        (["cmake", "-S", ".", "-B", "b"], {"CMAKE_GENERATOR": "Ninja"}, "env"),
        (["ninja", "-C", "b"], {}, "ninja"),
        (["ninja.exe"], {}, "ninja"),
    ],
)
def test_every_ninja_selection_is_named(tmp_path: Path, argv, env, selected) -> None:
    refusal = wbe.appcontainer_ninja_refusal(argv, env, tmp_path)
    assert refusal is not None and refusal.startswith(_NINJA_REASON), refusal
    assert f"selected_by={selected}" in refusal
    assert "host_commands" in refusal and "MinGW Makefiles" in refusal


@pytest.mark.parametrize(
    ("argv", "env"),
    [
        (["cmake", "-S", ".", "-B", "b", "-G", "MinGW Makefiles"], {"CMAKE_GENERATOR": "Ninja"}),
        (["cmake", "-S", ".", "-B", "b"], {"CMAKE_GENERATOR": "MinGW Makefiles"}),
        (["cmake", "-S", ".", "-B", "b"], {}),
        (["ctest", "--test-dir", "b"], {"CMAKE_GENERATOR": "Ninja"}),
        (["python", "-m", "pytest", "-k", "ninja"], {"CMAKE_GENERATOR": "Ninja"}),
        (["cmake", "-E", "echo", "Ninja"], {"CMAKE_GENERATOR": "Ninja"}),
        ([], {}),
    ],
)
def test_rows_that_never_run_ninja_are_not_refused(tmp_path: Path, argv, env) -> None:
    assert wbe.appcontainer_ninja_refusal(argv, env, tmp_path) is None


def test_a_cached_ninja_generator_is_named_for_build_and_reconfigure(tmp_path: Path) -> None:
    _cache(tmp_path / "b", "Ninja")
    _cache(tmp_path / "m", "MinGW Makefiles")
    for argv in (["cmake", "--build", "b"], ["cmake", "-S", ".", "-B", "b"]):
        refusal = wbe.appcontainer_ninja_refusal(argv, {}, tmp_path)
        assert refusal is not None and "selected_by=cmake_cache" in refusal, argv
    assert wbe.appcontainer_ninja_refusal(["cmake", "--build", "m"], {}, tmp_path) is None
    # No cache yet: nothing was selected, and nothing is guessed.
    assert wbe.appcontainer_ninja_refusal(["cmake", "--build", "none"], {}, tmp_path) is None


def test_a_preset_selecting_ninja_is_named(tmp_path: Path) -> None:
    (tmp_path / "CMakePresets.json").write_text(
        json.dumps(
            {
                "version": 6,
                "configurePresets": [
                    {"name": "base", "hidden": True, "binaryDir": "${sourceDir}/out/${presetName}"},
                    {"name": "gnu", "inherits": "base", "generator": "Ninja"},
                    {"name": "mk", "inherits": "base", "generator": "MinGW Makefiles"},
                ],
                "workflowPresets": [
                    {"name": "gnu", "steps": [{"type": "configure", "name": "gnu"}]}
                ],
            }
        ),
        encoding="utf-8",
    )
    for argv in (["cmake", "--preset", "gnu"], ["cmake", "--workflow", "--preset", "gnu"]):
        refusal = wbe.appcontainer_ninja_refusal(argv, {}, tmp_path)
        assert refusal is not None and "selected_by=preset" in refusal, argv
    assert wbe.appcontainer_ninja_refusal(["cmake", "--preset", "mk"], {}, tmp_path) is None


def test_the_launch_chokepoint_refuses_a_trampolined_ninja_row_before_any_win32_call(
    tmp_path: Path,
) -> None:
    from aiworkhub import windows_appcontainer as wac
    from test_windows_appcontainer import FakeWin32Api

    python = "C:\\Python312\\python.exe"
    trampoline = "import subprocess,sys;c=subprocess.call(sys.argv[1:]);sys.exit(c-(c>>31<<32))"
    fake = FakeWin32Api()
    with pytest.raises(wac.AppContainerError) as excinfo:
        wac.launch_appcontainer(
            wac.AppContainerRequest(
                argv=[python, "-c", trampoline, "cmake", "-S", ".", "-B", "b", "-G", "Ninja"],
                repo_id="repo_nf02670",
                worker_kind="claude_cli",
                working_directory=str(tmp_path),
                environment={"PATH": str(tmp_path)},
                agent_shell=False,
            ),
            api=fake,
        )
    assert excinfo.value.reason is wac.AppContainerReason.NINJA_NAMED_PIPE_APPCONTAINER
    assert str(excinfo.value).startswith(_NINJA_REASON)
    assert fake.identity is None and fake.creation is None


def test_an_absolute_worktree_dotnet_target_never_reaches_the_host_restore(
    tmp_path: Path, monkeypatch
) -> None:
    """A request worktree lives inside the canonical repo, so an absolute
    candidate path used to pass the repo test and was handed to the host
    ``dotnet restore`` itself, from a canonical cwd that did not exist."""
    from aiworkhub import worker_workspace_appcontainer_dotnet as dotnet_lane

    request = tmp_path / ".aiworkhub" / "runtime" / "worktrees" / _REQUEST_ID
    worktree, home = request / "worktree", request / "home"
    project = worktree / "cs" / "Probe.csproj"
    project.parent.mkdir(parents=True)
    home.mkdir()
    project.write_text(_CSPROJ.format(tfm="net8.0"), encoding="utf-8")
    workspace = SimpleNamespace(repo=tmp_path, path=worktree, home=home)
    canonical_cwd = dotnet_lane._canonical_dotnet_cwd(workspace, project.parent)

    assert dotnet_lane._canonical_dotnet_project(str(project), workspace, canonical_cwd) is None

    def _never(*_args, **_kwargs):
        raise AssertionError("a package-free candidate target seeds nothing on the host")

    monkeypatch.setattr(dotnet_lane, "_dotnet_restore_one", _never)
    assert dotnet_lane._appcontainer_dotnet_prerestore(
        ["dotnet", "build", str(project)], workspace, project.parent, home
    ) is None

    canonical = tmp_path / "cs" / "Probe.csproj"
    canonical.parent.mkdir()
    canonical.write_text(_CSPROJ.format(tfm="net8.0"), encoding="utf-8")
    assert dotnet_lane._canonical_dotnet_project(
        str(project), workspace, canonical_cwd
    ) == str(canonical)


def _fake_toolchain(parent: Path) -> tuple[Path, dict[str, str]]:
    """An llvm-mingw-shaped install: ``<root>/bin/{gcc,g++,mingw32-make}.exe``."""
    bin_dir = parent / "llvm-mingw" / "bin"
    bin_dir.mkdir(parents=True)
    for name in ("gcc.exe", "g++.exe", "mingw32-make.exe"):
        (bin_dir / name).write_bytes(b"MZ")
    return bin_dir, {"PATH": str(bin_dir), "PATHEXT": ".COM;.EXE;.BAT;.CMD"}


@pytest.mark.skipif(sys.platform != "win32", reason="PATHEXT resolution of native tools")
def test_a_native_build_plans_and_grants_its_toolchain_root(tmp_path: Path) -> None:
    from aiworkhub import windows_appcontainer as wac
    from test_windows_appcontainer import FakeWin32Api

    bin_dir, env = _fake_toolchain(tmp_path)
    root = os.path.realpath(bin_dir.parent)
    roots = wbe.native_toolchain_roots(["cmake", "-S", ".", "-B", "b"], env, tmp_path)
    assert roots == [(root, os.path.realpath(bin_dir / "gcc.exe"))]
    # -D names win over CMake's defaults, and a non-native head plans nothing.
    other = tmp_path / "other" / "bin"
    other.mkdir(parents=True)
    (other / "clang.exe").write_bytes(b"MZ")
    chosen = wbe.native_toolchain_tools(
        ["cmake", "-B", "b", f"-DCMAKE_C_COMPILER={other / 'clang.exe'}"], env, tmp_path
    )
    assert os.path.realpath(other / "clang.exe") in chosen
    assert wbe.native_toolchain_roots(["python", "-m", "pytest"], env, tmp_path) == []

    fake = FakeWin32Api()
    wac.launch_appcontainer(
        wac.AppContainerRequest(
            argv=[str(bin_dir / "gcc.exe"), "main.c"],
            repo_id="repo_nf02670",
            worker_kind="claude_cli",
            stdout_handle=101,
            stderr_handle=102,
            environment=env,
            agent_shell=False,
        ),
        api=fake,
    )
    assert f"grant:read_execute:{root}" in fake.events


@pytest.mark.skipif(sys.platform != "win32", reason="PATHEXT resolution of native tools")
def test_a_toolchain_root_holding_a_request_path_is_refused_by_name(tmp_path: Path) -> None:
    from aiworkhub import windows_appcontainer as wac
    from test_windows_appcontainer import FakeWin32Api

    bin_dir, env = _fake_toolchain(tmp_path)
    work = bin_dir.parent / "work"
    work.mkdir()
    fake = FakeWin32Api()
    with pytest.raises(wac.AppContainerError) as excinfo:
        wac.launch_appcontainer(
            wac.AppContainerRequest(
                argv=[str(bin_dir / "gcc.exe"), "main.c"],
                repo_id="repo_nf02670",
                worker_kind="claude_cli",
                environment=env,
                filesystem_grants=[wac.ContainerGrant(str(work), "modify")],
                agent_shell=False,
            ),
            api=fake,
        )
    message = str(excinfo.value)
    assert "toolchain_grant_failed: native_toolchain toolchain root" in message
    assert repr(os.path.realpath(bin_dir.parent)) in message
    assert fake.creation is None


def test_the_canary_env_names_only_this_request_for_every_grant_plan_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host lane runs this file under another request's home (measured:
    ``USERPROFILE=...\\worktrees\\union2_...\\home``).  Inherited, that home
    became a modify grant and every live row was refused as a protected tree;
    each grant-plan key must name this request's own home instead."""
    from aiworkhub import windows_appcontainer as wac

    foreign = tmp_path / "outer" / ".aiworkhub" / "runtime" / "worktrees" / "union2" / "home"
    foreign.mkdir(parents=True)
    for key in (*wac._REQUEST_SCOPED_ENV_KEYS, "HOMEDRIVE", "HOMEPATH"):
        monkeypatch.setenv(key, str(foreign))
    root = tmp_path / "r"
    root.mkdir()
    request = _request(root)

    home_key = os.path.normcase(os.path.normpath(str(request.home)))
    for key in wac._REQUEST_SCOPED_ENV_KEYS:
        value = next((v for k, v in request.env.items() if k.upper() == key.upper()), "")
        if value:
            assert wac._within(os.path.normcase(os.path.normpath(value)), home_key), (key, value)
    assert request.env["USERPROFILE"] == str(request.home)
    foreign_key = os.path.normcase(os.path.normpath(str(foreign)))
    granted = [grant.path for grant in wac.request_scoped_grants(request.env)]
    assert granted, request.env
    assert all(
        not wac._within(os.path.normcase(os.path.normpath(path)), foreign_key)
        for path in granted
    ), granted


# ---------------------------------------------------------------------------
# the LLVM refusal: an LLVM driver whose own path the container cannot expand
# ---------------------------------------------------------------------------


def _llvm_mingw_bin(parent: Path, *extra: str) -> Path:
    """An llvm-mingw-shaped ``bin``: wrappers beside the versioned clang driver."""
    bin_dir = parent / "llvm-mingw" / "bin"
    bin_dir.mkdir(parents=True)
    for name in ("gcc.exe", "g++.exe", "clang.exe", "clang-22.exe", "mingw32-make.exe", *extra):
        (bin_dir / name).write_bytes(b"MZ")
    return bin_dir


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("clang.exe", True),
        ("clang++.exe", True),
        ("clang-22.exe", True),
        ("clang-cl.exe", True),
        ("x86_64-w64-mingw32-clang.exe", True),
        ("ld.lld.exe", True),
        ("lld-link.exe", True),
        ("llvm-ar.exe", True),
        ("gcc.exe", True),  # the llvm-mingw wrapper: clang-22.exe sits beside it
        ("g++.exe", True),
        ("mingw32-make.exe", False),
        ("cmake.exe", False),
    ],
)
def test_an_llvm_driver_is_named_by_its_stem_or_the_clang_it_wraps(
    tmp_path: Path, name: str, expected: bool
) -> None:
    bin_dir = _llvm_mingw_bin(tmp_path)
    assert wbe.is_llvm_driver(str(bin_dir / name)) is expected


def test_a_gnu_gcc_is_not_an_llvm_driver_even_beside_a_clang(tmp_path: Path) -> None:
    gnu = tmp_path / "gnu" / "bin"
    gnu.mkdir(parents=True)
    (gnu / "gcc.exe").write_bytes(b"MZ")
    assert wbe.is_llvm_driver(str(gnu / "gcc.exe")) is False
    mixed = _llvm_mingw_bin(tmp_path, "x86_64-w64-mingw32-gcc-14.2.0.exe")
    assert wbe.is_llvm_driver(str(mixed / "gcc.exe")) is False
    assert wbe.is_llvm_driver(str(mixed / "clang.exe")) is True


@pytest.mark.parametrize(
    ("tool", "listable", "expected"),
    [
        # Measured on the host: the llvm-mingw WinGet install fails at C:\ -> Users.
        (
            "C:\\Users\\user\\AppData\\Local\\llvm-mingw\\bin\\clang-22.exe",
            ["C:\\Program Files", "C:\\Users\\user\\AppData\\Local\\llvm-mingw"],
            ("C:\\", "Users"),
        ),
        ("D:\\Work\\llvm\\bin\\clang.exe", ["D:\\Work\\llvm"], ("D:\\", "Work")),
        # Measured: VS's clang-cl expands -- no 8.3-shaped name under the root.
        (
            "C:\\Program Files\\Microsoft Visual Studio\\2022\\Enterprise\\VC\\Tools"
            "\\Llvm\\x64\\bin\\clang-cl.exe",
            ["C:\\Program Files", "C:\\Program Files (x86)", "C:\\Windows"],
            None,
        ),
        # A root directly under the drive whose own name is not 8.3-shaped.
        (
            "C:\\llvm-mingw-20260616-ucrt-x86_64\\bin\\clang-22.exe",
            ["c:/LLVM-MINGW-20260616-ucrt-x86_64/"],
            None,
        ),
        # Granted root, but its unlistable parent holds an 8.3-shaped name.
        ("C:\\tools\\llvm\\bin\\clang.exe", ["C:\\tools\\llvm"], ("C:\\", "tools")),
    ],
)
def test_the_first_unlistable_parent_of_an_8dot3_shaped_component_is_named(
    tool: str, listable: list[str], expected: tuple[str, str] | None
) -> None:
    assert wbe.llvm_unlistable_parent(tool, listable) == expected


@pytest.mark.skipif(sys.platform != "win32", reason="PATHEXT resolution of native tools")
def test_an_llvm_row_is_refused_by_name_and_other_rows_never_ask(tmp_path: Path) -> None:
    bin_dir = _llvm_mingw_bin(tmp_path)
    env = {"PATH": str(bin_dir), "PATHEXT": ".COM;.EXE;.BAT;.CMD"}
    refusal = wbe.appcontainer_llvm_refusal(
        [str(bin_dir / "gcc.exe"), "-c", "main.c"], env, tmp_path, listable=lambda: []
    )
    assert refusal is not None and refusal.startswith(f"{_LLVM_REASON}: "), refusal
    assert repr(os.path.realpath(bin_dir / "gcc.exe")) in refusal
    assert "host_commands" in refusal and "GetLongPathNameW" in refusal
    configure = ["cmake", "-S", ".", "-B", "b", f"-DCMAKE_C_COMPILER={bin_dir / 'gcc.exe'}"]
    configured = wbe.appcontainer_llvm_refusal(configure, env, tmp_path, listable=lambda: [])
    assert (configured or "").startswith(f"{_LLVM_REASON}: "), configured

    def _never() -> list[str]:
        raise AssertionError("listable is resolved only for an LLVM row")

    for argv in (["ctest", "--test-dir", "b"], ["python", "-m", "pytest"], []):
        assert wbe.appcontainer_llvm_refusal(argv, env, tmp_path, listable=_never) is None
    # Every component listable: the driver can expand its path, nothing refused.
    root = os.path.splitdrive(str(tmp_path))[0] + "\\"
    assert wbe.appcontainer_llvm_refusal(
        [str(bin_dir / "clang.exe"), "--version"], env, tmp_path, listable=lambda: [root]
    ) is None


@pytest.mark.skipif(sys.platform != "win32", reason="PATHEXT resolution of native tools")
def test_the_launch_chokepoint_refuses_an_llvm_row_before_any_win32_call(
    tmp_path: Path,
) -> None:
    from aiworkhub import windows_appcontainer as wac
    from test_windows_appcontainer import FakeWin32Api

    bin_dir = _llvm_mingw_bin(tmp_path)
    fake = FakeWin32Api()
    with pytest.raises(wac.AppContainerError) as excinfo:
        wac.launch_appcontainer(
            wac.AppContainerRequest(
                argv=[str(bin_dir / "gcc.exe"), "-c", "main.c"],
                repo_id="repo_nf02670",
                worker_kind="claude_cli",
                working_directory=str(tmp_path),
                environment={"PATH": str(bin_dir), "PATHEXT": ".COM;.EXE;.BAT;.CMD"},
                agent_shell=False,
            ),
            api=fake,
        )
    assert excinfo.value.reason is wac.AppContainerReason.LLVM_LONG_PATH_APPCONTAINER
    assert str(excinfo.value).startswith(_LLVM_REASON)
    assert fake.identity is None and fake.creation is None
