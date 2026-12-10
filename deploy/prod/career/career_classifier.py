"""Isolated career classification runtime (Phase A4-c3). One prompt in, one model reply out; nothing else.

The career extractor and entity resolver ask a model to classify a message or compare two records. Today they run
`hermes -z` with the agent's Hermes home, which the agent can write: its config, plugins, skills and hooks are loaded
by that call, so the agent could change what the career process executes. This runtime replaces that call for the
career identity:

- **Run as** `/usr/bin/python3 -I -S -B <root-owned path>/career_classifier.py`:
  - `-I` ignores every PYTHON* variable, the user site directory, the current directory and the script's directory;
  - `-S` skips `site`, so no `.pth`, `sitecustomize` or `usercustomize` file runs;
  - `-B` writes no bytecode.
  Only the standard library is imported.
- **Config.** It loads exactly one config file at a fixed root-owned path (no home directory, no Hermes home, no
  plugins, skills, tools, MCP, hooks or memory). It refuses the config, and itself, if the identity running it could
  modify either, and it refuses to run as root.
- **Model credential.** One key, from `$CREDENTIALS_DIRECTORY/classifier_api_key` (systemd `LoadCredential=`). Never
  printed.
- **Request.** One OpenAI-compatible chat completion: the prompt as the single user message, no tools. The endpoint
  is HTTPS, or the loopback provider gate. Proxies from the environment are ignored, redirects are never followed,
  and request and reply sizes are capped. The request names this client in its User-Agent (`USER_AGENT`): some
  providers' edges refuse the standard library's default `Python-urllib/x.y`.
- **Protocol.** The prompt arrives on stdin, the reply text is written to stdout, exit 0. Any failure exits non-zero
  with a short reason on stderr (never the key, prompt or reply).

The prompt text and the parsing of the reply stay in the existing extractor and resolver code, unchanged (see
isolated_classifier.py).
"""
import json
import os
import stat
import sys
import urllib.error
import urllib.request

CONFIG_PATH = "/etc/lilith-career/classifier.json"
CRED_DIR_VAR = "CREDENTIALS_DIRECTORY"  # systemd LoadCredential= directory
CONFIG_KEYS = {"base_url", "model", "timeout_seconds", "max_output_tokens", "reasoning_effort"}
MAX_PROMPT_BYTES = 65536
MAX_REPLY_BYTES = 262144
LOOPBACK_PREFIXES = ("http://127.0.0.1:", "http://[::1]:")
USER_AGENT = "lilith-career-classifier/1.0"  # truthful client name; Groq's edge refuses the urllib default (1010)


class Refused(Exception):
    """A short reason code; never contains a secret, the prompt or the reply."""


def _modifiable(path, posix=None):
    """Could the running identity change this file, or replace it through its directory?"""
    posix = os.name == "posix" if posix is None else posix
    if os.access(path, os.W_OK):
        return True
    if posix:
        st = os.stat(path)
        if st.st_uid == os.geteuid() or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return True
        return os.access(os.path.dirname(os.path.abspath(path)) or "/", os.W_OK)
    return False


def check_identity(script_path, posix=None):
    posix = os.name == "posix" if posix is None else posix
    if posix and os.geteuid() == 0:
        raise Refused("refuses_to_run_as_root")
    if _modifiable(script_path, posix):
        raise Refused("runtime_modifiable_by_caller")


def load_config(path=CONFIG_PATH):
    try:
        if _modifiable(path):
            raise Refused("config_modifiable_by_caller")
        with open(path, "rb") as fh:
            raw = fh.read(16385)
    except OSError:
        raise Refused("config_unreadable") from None
    try:
        config = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("config_invalid") from None
    if not isinstance(config, dict) or not set(config) <= CONFIG_KEYS or not {"base_url", "model"} <= set(config):
        raise Refused("config_invalid")
    base = config["base_url"]
    if not isinstance(base, str) or not (base.startswith("https://") or base.startswith(LOOPBACK_PREFIXES)):
        raise Refused("endpoint_not_allowed")
    if "@" in base.split("/")[2] or not isinstance(config["model"], str) or not config["model"]:
        raise Refused("config_invalid")
    timeout = config.get("timeout_seconds", 120)
    tokens = config.get("max_output_tokens", 1024)
    effort = config.get("reasoning_effort")
    if not (isinstance(timeout, int) and 1 <= timeout <= 300 and isinstance(tokens, int) and 16 <= tokens <= 8192):
        raise Refused("config_invalid")
    if effort is not None and effort not in ("minimal", "low", "medium", "high", "none"):
        raise Refused("config_invalid")
    return {"base_url": base.rstrip("/"), "model": config["model"], "timeout_seconds": timeout,
            "max_output_tokens": tokens, "reasoning_effort": effort}


def load_key(env):
    cred_dir = env.get(CRED_DIR_VAR)
    if not cred_dir:
        raise Refused("credential_missing")
    try:
        with open(os.path.join(cred_dir, "classifier_api_key"), "rb") as fh:
            key = fh.read(4097).decode("ascii").strip()
    except (OSError, UnicodeDecodeError):
        raise Refused("credential_missing") from None
    if not key or len(key) > 4096 or any(c.isspace() for c in key):
        raise Refused("credential_invalid")
    return key


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def complete(prompt, config, key, opener=None):
    body = {"model": config["model"], "messages": [{"role": "user", "content": prompt}], "n": 1, "stream": False,
            "max_tokens": config["max_output_tokens"]}
    if config["reasoning_effort"]:
        body["reasoning_effort"] = config["reasoning_effort"]
    req = urllib.request.Request(config["base_url"] + "/chat/completions", data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json", "Authorization": "Bearer " + key,
                                          "User-Agent": USER_AGENT},
                                 method="POST")
    try:
        with (opener or _opener()).open(req, timeout=config["timeout_seconds"]) as resp:
            if resp.status != 200:
                raise Refused(f"provider_status_{resp.status}")
            raw = resp.read(MAX_REPLY_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise Refused(f"provider_status_{exc.code}") from None
    except (OSError, ValueError):
        raise Refused("provider_unreachable") from None
    if len(raw) > MAX_REPLY_BYTES:
        raise Refused("reply_too_large")
    try:
        reply = json.loads(raw.decode("utf-8"))
        content = reply["choices"][0]["message"]["content"]
    except (UnicodeDecodeError, ValueError, KeyError, IndexError, TypeError):
        raise Refused("reply_invalid") from None
    if not isinstance(content, str):
        raise Refused("reply_invalid")
    return content


def main(argv=None, stdin=None, stdout=None, stderr=None, env=None, config_path=CONFIG_PATH):
    stdin = stdin or sys.stdin.buffer
    stdout, stderr = stdout or sys.stdout, stderr or sys.stderr
    env = os.environ if env is None else env
    try:
        check_identity(os.path.abspath(__file__))
        config = load_config(config_path)
        key = load_key(env)
        raw = stdin.read(MAX_PROMPT_BYTES + 1)
        if not raw or len(raw) > MAX_PROMPT_BYTES:
            raise Refused("prompt_size")
        try:
            prompt = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise Refused("prompt_invalid") from None
        stdout.write(complete(prompt, config, key))
        stdout.flush()
        return 0
    except Refused as exc:
        stderr.write(f"CAREER CLASSIFIER REFUSED {exc}\n")
        return 3


if __name__ == "__main__":
    sys.exit(main())
