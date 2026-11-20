# PlatformIO pre-build script (Windows port): generates include/display_config.h from
# config/display.yaml by running deskbuddy.firmware_header with the repo's own Python.
# PlatformIO's interpreter may lack PyYAML and the deskbuddy package, so this runs a subprocess.
# Interpreter: <repo>/.venv, then the DESKBUDDY_PYTHON environment variable, then this Python
# with the repo root on PYTHONPATH.
import os
import subprocess
import sys

Import("env")  # noqa: F821  (provided by SCons)

PROJECT_DIR = env.subst("$PROJECT_DIR")  # noqa: F821
REPO_ROOT = os.path.dirname(os.path.abspath(PROJECT_DIR))
HEADER = os.path.join(PROJECT_DIR, "include", "display_config.h")


def _interpreter():
    venv = os.path.join(REPO_ROOT, ".venv")
    for candidate in (os.path.join(venv, "Scripts", "python.exe"), os.path.join(venv, "bin", "python")):
        if os.path.isfile(candidate):
            return candidate, None
    override = os.environ.get("DESKBUDDY_PYTHON")
    if override:
        return override, None
    path = os.environ.get("PYTHONPATH")
    return sys.executable, REPO_ROOT + (os.pathsep + path if path else "")


def _generate():
    python, pythonpath = _interpreter()
    child_env = dict(os.environ)
    if pythonpath is not None:
        child_env["PYTHONPATH"] = pythonpath
    command = [python, "-m", "deskbuddy.firmware_header", "--output", HEADER]
    try:
        result = subprocess.run(command, cwd=REPO_ROOT, env=child_env, capture_output=True, text=True)
    except OSError as exc:
        sys.stderr.write("display_config.h: cannot run %s (%s)\n" % (python, exc))
        env.Exit(1)  # noqa: F821
        return
    if result.returncode != 0:
        sys.stderr.write(result.stdout + result.stderr)
        sys.stderr.write(
            "display_config.h: generation failed with %s (exit %d); fix config/display.yaml "
            "or set DESKBUDDY_PYTHON to a Python with PyYAML\n" % (python, result.returncode)
        )
        env.Exit(1)  # noqa: F821
        return
    print("display_config.h: " + result.stdout.strip())


_generate()
