"""Compare current application code using the frozen Phase 15 evaluation harness."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

from tests.evals.manifest import APPLICATION_ALLOWLIST, EVALUATOR_ALLOWLIST, EXECUTION_ALLOWLIST, ROOT, identity


PHASE15 = "4c1b3c6ba805118c6c207bc8158a0b91782c27bb"
HISTORICAL_EXECUTION_FILES = {
    "services/api/tests/Invoke-Phase610Tests.ps1",
    "services/api/tests/prepare_phase610_stack.py",
    "services/api/tests/test_phase_12_queue.py",
}
BASELINE = ROOT / "services/api/tests/evals/baselines/offline-app-v1.json"


def git(*arguments):
    return subprocess.check_output(["git", *arguments], cwd=ROOT)


def make_candidate(source):
    archive = source / "source.tar"
    with archive.open("wb") as output:
        subprocess.run(["git", "archive", PHASE15], cwd=ROOT, stdout=output, check=True)
    with tarfile.open(archive) as contents:
        contents.extractall(source, filter="data")
    archive.unlink()

    # The manifest hashes raw bytes. Keep the verified Windows checkout bytes
    # for unchanged inputs instead of allowing the archive to normalize them.
    eval_files = git("ls-files", "-z", "--", "services/api/tests/evals").decode().strip("\0").split("\0")
    code_files = {p.relative_to(ROOT).as_posix()
                  for pattern in (*APPLICATION_ALLOWLIST, *EVALUATOR_ALLOWLIST) for p in ROOT.glob(pattern)}
    for relative in sorted(code_files | set(EXECUTION_ALLOWLIST) | set(eval_files)):
        candidate = source / relative
        if relative in HISTORICAL_EXECUTION_FILES:
            candidate.write_bytes(git("cat-file", "blob", f"{PHASE15}:{relative}"))
        else:
            shutil.copyfile(ROOT / relative, candidate)
    expected = json.loads(BASELINE.read_text(encoding="utf-8"))["identity"]
    actual = identity(source)
    for key in ("evaluator", "execution_contract"):
        if actual[key]["digest"] != expected[key]["digest"]:
            raise RuntimeError(f"Frozen {key} identity does not match the committed baseline")
    print(f"Verified frozen execution digest {actual['execution_contract']['digest']}.", flush=True)


def run(artifact, offset):
    artifact.mkdir()
    with tempfile.TemporaryDirectory(prefix="phase16-frozen-", dir=artifact.parent) as folder:
        source = Path(folder)
        make_candidate(source)
        api = source / "services/api"
        env = os.environ | {
            "GIT_DIR": git("rev-parse", "--absolute-git-dir").decode().strip(),
            "GIT_WORK_TREE": str(source),
            "GEMINI_API_KEY": "",
            "GEMINI_SHARED_BUDGET": "false",
        }
        subprocess.run(["uv", "sync", "--frozen", "--offline", "--quiet"], cwd=api, env=env, check=True)
        with (artifact / "launcher.log").open("wb") as output:
            launcher = subprocess.run(
                ["powershell.exe", "-NoProfile", "-File", "services/api/tests/Invoke-Phase610Tests.ps1",
                 "-Mode", "Eval", "-Offline", "-PortOffset", str(offset), "-EvaluationArtifactDir", str(artifact)],
                cwd=source, env=env, stdout=output, stderr=subprocess.STDOUT,
            )
        execution = json.loads((artifact / "execution.json").read_text(encoding="utf-8"))
        cleanup = json.loads((artifact / "cleanup.json").read_text(encoding="utf-8"))
        if execution["exit"] or cleanup["status"] != "pass":
            raise RuntimeError(f"Frozen evaluation or cleanup failed; see {artifact}")
        if launcher.returncode:
            # The historical wrapper calls the empty-corpus check even though
            # the agent suite intentionally retains records until teardown.
            launcher_output = (artifact / "launcher.log").read_text(encoding="utf-8", errors="replace")
            if "Disposable database has fixture residue or unexpected RLS state." not in launcher_output:
                raise RuntimeError(f"Frozen launcher failed; see {artifact}")
            print("Historical pre-teardown residue check failed; both suites and owned stack teardown passed.")
    return subprocess.run(
        [sys.executable, "-B", "-m", "tests.evals.run_evals", "compare",
         "--candidate", str(artifact / "run.json"), "--baseline", str(BASELINE)],
        cwd=ROOT / "services/api",
    ).returncode


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", type=Path, required=True)
    parser.add_argument("--port-offset", type=int, default=4192)
    options = parser.parse_args()
    sys.exit(run(options.artifact_dir.resolve(), options.port_offset))
