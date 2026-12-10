# Isolated career classification runtime (Phase A4-c3)

The career extractor (`lilith_classify`) and entity resolver (`lilith_resolve`) ask a model to classify a message or
compare two records. Today they run `hermes -z` with the agent's Hermes home. The agent can write that home (its
config, plugins, skills, hooks), and the call loads all of it. The agent can therefore change what the career process
executes.

This PR replaces that call for the career identity with a minimal runtime that is not Hermes. It is not another
broadly privileged Hermes runtime: it has no tools, plugins, skills, MCP, hooks, memory or home directory.

**Status: DEV only, synthetic tests, nothing installed or wired.** No production service, credential or data change.
The runtime is wired into ingestion and the resolver by the A4 unit work (c4).

## Pieces

| File | Role |
|---|---|
| `career_classifier.py` | the runtime: prompt on stdin, reply on stdout, one chat completion |
| `isolated_classifier.py` | `install(module)` replaces `subprocess` in the extractor or resolver with a stand-in that serves exactly the classification call |

## Isolation

- **Started as** `/usr/bin/python3 -I -S -B <root-owned release>/career_classifier.py`, with `/` as the working
  directory and an environment reduced to `CREDENTIALS_DIRECTORY`:
  - `-I` ignores every `PYTHON*` variable, the user site directory, the working directory and the script's
    directory;
  - `-S` skips `site`, so no `.pth`, `sitecustomize` or `usercustomize` file runs.
- **Standard library only.** No dynamic code (`exec`, `eval`, `importlib`, `__import__`), no subprocess, and no home
  directory lookup. Tests check this.
- **One config file, at a fixed root-owned path** (`/etc/lilith-career/classifier.json`). The runtime refuses:
  - the config, if the running identity could modify it: writable, owned by the caller, group or world writable, or
    in a directory the caller can write;
  - itself, under the same rule;
  - to run as root.
- **One model key**, from `$CREDENTIALS_DIRECTORY/classifier_api_key` (systemd `LoadCredential=`). It is never printed.
- **Request policy.** One OpenAI-compatible chat completion:
  - the prompt as the single user message, `n=1`, no streaming and no tools;
  - an HTTPS endpoint, or the loopback provider gate;
  - environment proxies ignored, redirects never followed, prompt and reply sizes capped.
  - a fixed, truthful `User-Agent` (`lilith-career-classifier/1.0`): Groq's edge refuses the standard library's
    default `Python-urllib/x.y` with HTTP 403 (Cloudflare 1010).
- **The stand-in.** It accepts exactly
  `[HERMES, "--reasoning", "minimal", "-z", <prompt>]` with `capture_output=True, text=True, timeout=120`. Any other
  call, option or `subprocess` attribute raises. The installed module can no longer start Hermes, or anything else.

### Config

Root-owned, `root:root 0644`, in a root-owned directory:

```json
{"base_url": "https://<provider>/v1", "model": "<model>", "timeout_seconds": 120, "max_output_tokens": 1024,
 "reasoning_effort": "minimal"}
```

`base_url` may instead be the loopback provider gate (`http://127.0.0.1:<port>/...`), which holds the provider key
itself.

## Unchanged

- **Prompts and parsing.** The extractor's and resolver's prompt text, reply parsing and decisions are the existing
  code: only the process that answers changes.
- **Failure behaviour.** A failing runtime returns a non-zero exit, exactly as a failing `hermes -z` did, so the
  existing code falls back the same way. For the extractor, an exit-0 reply that is not an answer (neither exactly
  `IGNORE` nor JSON with a valid stage and a numeric confidence, judged by the extractor's own parser) is reported
  the same way. Each such run is counted (`failures`), and ingestion retries the message instead of reading it as an
  ignore decision (see README, "Classifier failures").

## Open validation before activation (DEV, P-8)

- **Hermes' extra context.** `hermes -z` may add its own system prompt or context to the prompt. This runtime sends
  the prompt alone. Before switching, measure the classification and resolver decisions of both paths on synthetic
  messages, and record any difference. P-8 also measures what `hermes -z` loads today.
- **Model and provider.** These come from the root-owned config. Choosing them, and issuing the classifier key, are
  separate approved steps (no credential is issued here).

## Tests

`services/core-api/tests/test_career_classifier.py` (synthetic, loopback fake provider) covers:
- **Isolation.** The test plants code in every place an agent can write:
  - `PYTHONSTARTUP`;
  - `PYTHONPATH` with `sitecustomize`, `usercustomize` and a shadow `json`;
  - a user-site `.pth`;
  - shadow modules beside the script and in the working directory;
  - a Hermes home with config and plugins;
  - proxy variables.

  The plants run without the flags (control) and never with them. The model comes from the root config, not the
  agent's.
- **Ownership.** POSIX semantics, simulated; plus a real root-owned run where passwordless `sudo` is available (CI).
- **The stand-in.** The call shape, the environment reduced to `CREDENTIALS_DIRECTORY`, and no other `subprocess`
  surface.
- **Parity with the preserved code.** The historical `lilith_classify` and `lilith_resolve`, executed from source:
  identical prompts and identical parsed results over several replies, failures included.
- **End to end.** The extractor's real function runs through the real runtime.
- **Request policy, config, key and protocol.** Failures never contain the key, prompt or reply.
