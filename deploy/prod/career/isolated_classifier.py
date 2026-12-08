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

For the extractor, a reply that is not an answer (neither exactly IGNORE nor a classification its own parser accepts
with a valid stage and a numeric confidence) is reported as a failed run, like a provider refusal. The extractor
then returns None exactly as before, and the stand-in's `failures` count tells career_ingest_api to retry it.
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

    def __init__(self, hermes_path, env, python=PYTHON, classifier=CLASSIFIER, runner=_subprocess.run, answer=None):
        self._hermes = str(hermes_path)
        self._env = {k: env[k] for k in ENV_KEEP if k in env}
        self._argv = [str(python), *FLAGS, str(classifier)]
        self._runner = runner
        self._answer = answer      # reply -> is it an answer at all (a decision)? None: every exit-0 reply is one
        self.calls = 0
        # Classifier runs that gave no answer: exit != 0 (provider refusal, rate limit, transport), a timeout, or a
        # reply that is neither a valid IGNORE nor a valid classification. The extractor reads all of these as "no
        # career event"; career_ingest_api reads this count so that such a message is retried by a later run instead
        # of being taken as an ignore decision.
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
        stdout = proc.stdout.decode("utf-8", "replace")
        if proc.returncode != 0:
            self.failures += 1
        elif self._answer is not None and not self._answer(stdout):
            # Exit 0, but not an answer: reported to the extractor as a failed run (it then returns None as before).
            self.failures += 1
            return _subprocess.CompletedProcess(args, 3, "", "career classifier reply is not a valid answer")
        return _subprocess.CompletedProcess(args, proc.returncode, stdout,
                                            proc.stderr.decode("utf-8", "replace")[:500])

    def __getattr__(self, name):
        raise IsolationError(f"subprocess.{name} is not available to the career classification path")


def extractor_answer(module):
    """Whether a reply is an answer, judged by career_extractor_v2's own parser and stage list: exactly IGNORE, or a
    JSON object with a valid stage and a numeric confidence. Anything else (prose, broken JSON, an unknown stage, a
    missing or non-numeric confidence) is the model failing to answer, not a decision to ignore the email."""
    parse, stages = module.parse_json_from_output, module.VALID_STAGES

    def answer(reply: str) -> bool:
        if reply.strip() == "IGNORE":
            return True
        data = parse(reply)
        if not isinstance(data, dict) or data.get("stage") not in stages:
            return False
        try:
            confidence = float(data["confidence"])
        except (KeyError, TypeError, ValueError):
            return False
        return abs(confidence) != float("inf") and confidence == confidence    # finite (NaN != NaN)
    return answer


def install(module, env=None, **kwargs) -> IsolatedSubprocess:
    """Replace module.subprocess (career_extractor_v2 or entity_resolver) with the isolated stand-in. For the
    extractor (it has parse_json_from_output and VALID_STAGES), replies are also checked to be answers."""
    if "answer" not in kwargs and hasattr(module, "parse_json_from_output") and hasattr(module, "VALID_STAGES"):
        kwargs["answer"] = extractor_answer(module)
    stand_in = IsolatedSubprocess(module.HERMES, _os.environ if env is None else env, **kwargs)
    module.subprocess = stand_in
    return stand_in
