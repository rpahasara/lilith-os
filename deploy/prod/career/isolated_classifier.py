#!/usr/bin/env python3
"""Route the career model calls to the isolated classifier (Phase A4-c3), with the prompts and parsing unchanged.

career_extractor_v2.lilith_classify and entity_resolver.lilith_resolve build their prompt, run

    subprocess.run([str(HERMES), "--reasoning", "minimal", "-z", prompt], capture_output=True, text=True, timeout=120)

and parse proc.stdout. install(module) replaces that module's `subprocess` with a narrow stand-in. The stand-in
accepts exactly that call and runs the isolated classifier instead:

    /usr/bin/python3 -I -S -B <root-owned release>/career_classifier.py

The prompt goes on stdin, in a minimal environment and with `/` as the working directory. It returns the reply as
proc.stdout. Any other subprocess use by that module raises: the module can no longer start Hermes, or anything else.
The prompt text, the reply parsing and the decisions are the existing code, byte for byte.
"""
from __future__ import annotations

import os as _os
import subprocess as _subprocess
from pathlib import Path

PYTHON = "/usr/bin/python3"
FLAGS = ("-I", "-S", "-B")
CLASSIFIER = Path(__file__).resolve().parent / "career_classifier.py"
CRED_DIR_VAR = "CREDENTIALS_DIRECTORY"  # systemd LoadCredential= directory
ENV_KEEP = (CRED_DIR_VAR,)  # the classifier's only input besides stdin and its root-owned config
if _os.name == "nt":  # development hosts only: Windows sockets need SYSTEMROOT. Production is Linux.
    ENV_KEEP += ("SYSTEMROOT",)
TIMEOUT = 120


class IsolationError(RuntimeError):
    """A call that the isolated runtime does not serve."""


class IsolatedSubprocess:
    """The only subprocess surface an installed module keeps."""

    CompletedProcess = _subprocess.CompletedProcess
    TimeoutExpired = _subprocess.TimeoutExpired
    SubprocessError = _subprocess.SubprocessError

    def __init__(self, hermes_path, env, python=PYTHON, classifier=CLASSIFIER, runner=_subprocess.run):
        self._hermes = str(hermes_path)
        self._env = {k: env[k] for k in ENV_KEEP if k in env}
        self._argv = [str(python), *FLAGS, str(classifier)]
        self._runner = runner
        self.calls = 0
        # Classifier runs that did not answer (exit != 0: provider refusal, rate limit, invalid reply; or a timeout).
        # The extractor reads such a run as "no career event"; career_ingest_api reads this count so that a failed
        # classification is retried by a later run instead of being taken as an ignore decision.
        self.failures = 0

    def run(self, args, **kwargs):
        if not (isinstance(args, list) and len(args) == 5 and args[:4] == [self._hermes, "--reasoning", "minimal", "-z"]
                and isinstance(args[4], str)):
            raise IsolationError("only the career classification call is served")
        if kwargs != {"capture_output": True, "text": True, "timeout": TIMEOUT}:
            raise IsolationError("unexpected subprocess options")
        self.calls += 1
        try:
            proc = self._runner(self._argv, input=args[4].encode("utf-8"), capture_output=True, timeout=TIMEOUT,
                                env=dict(self._env), cwd="/", check=False)
        except _subprocess.TimeoutExpired:      # a failed run like any other: no answer, retried later
            self.failures += 1
            return _subprocess.CompletedProcess(args, 124, "", "career classifier timed out")
        if proc.returncode != 0:
            self.failures += 1
        return _subprocess.CompletedProcess(args, proc.returncode, proc.stdout.decode("utf-8", "replace"),
                                            proc.stderr.decode("utf-8", "replace")[:500])

    def __getattr__(self, name):
        raise IsolationError(f"subprocess.{name} is not available to the career classification path")


def install(module, env=None, **kwargs) -> IsolatedSubprocess:
    """Replace module.subprocess (career_extractor_v2 or entity_resolver) with the isolated stand-in."""
    stand_in = IsolatedSubprocess(module.HERMES, _os.environ if env is None else env, **kwargs)
    module.subprocess = stand_in
    return stand_in
