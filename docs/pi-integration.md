# Pi integration

Pi is the canonical reference host for NeuralEngine local GENERAL, CODE, and
PATCH. The integration baseline is Pi 1.0.0; check `pi --version` on the host.
The model catalog is user-managed, so installed resource packaging alone does
not prove model/provider readiness.

## Distribution and launch

Run `uv run --no-sync python scripts/sync-pi-resources` from the repository.
`integrations/pi/manifest.json` is the resource inventory. GLOBAL resources
(Command Protocol and model lifecycle extension) install into `~/.pi/agent/`.
Each must load exactly once, including outside the repository. Never put their
copies in `.pi/skills/command-protocol` or `.pi/extensions/`.
PROJECT_LOCAL `.pi/` retains Guard, local-models, development and roles skills,
prompts, settings, and the system-context adapter. Guard imports the canonical
Governor from `control-plane/`. The development skill loads
`.claude/skills/neuralengine/SKILL.md`; `AGENTS.md` remains project authority.

The local projection resolves the manifest from its own location or the
canonical `~/Work/NeuralEngine` checkout, independent of Pi's working directory.
`NEURALENGINE_MANIFEST` explicitly overrides that lookup. Missing, unreadable,
or invalid local configuration disables only the NeuralEngine provider and logs
a warning; Pi's remote providers remain available.

From the repository, `pi` defaults to DeepSeek Flash. Select a local model explicitly, or use the explicit runner:

```bash
scripts/pi-local general -- PI_ARGS...
scripts/pi-local code --policy PATH -- PI_ARGS...
scripts/pi-local patch --policy PATH -- PI_ARGS...
scripts/pi-model status
```

Approve project resources interactively when Pi requests approval. No
experimental project launcher is required. `.pi/settings.json` explicitly
references project skills, Guard, and prompts; the default is DeepSeek Flash.

## Roles and provider contract

| Role | Provider | Model |
| --- | --- | --- |
| GENERAL | `neuralengine-local` | Qwen4-35B-A3B UD-Q4_K_XL |
| CODE | `neural-code` | Nemotron Q5 |
| PATCH | `local-gptoss` | GPT-OSS |
| VISION | none | UNFILLED, refused |

REVIEW and SEEK are GENERAL workflow overlays. CODE uses context 32768,
batch 2048, ubatch 512. CODE and PATCH require a Governor policy with matching
ROLE; UI confirmation cannot bypass bounded policy. Select local models
explicitly; a skill declaration alone does not bind a model.

Other cloud escalation requires explicit operator selection and a stated reason.
Optional DeepSeek FLASH (`deepseek/deepseek-flash`) and PRO
(`deepseek/deepseek-v4-pro`) remain cloud choices, with no automatic cloud
fallback. There is no DeepSeek-only project model filter. Private `auth.json`
and environment credentials stay outside the repository. `models-store.json`
is a cached catalog, not authorization or readiness evidence. Never print,
copy, or commit credentials.

## Lifecycle ownership

The global extension reacts to actual `model_select`, calls the machine API
`scripts/llm switch-json qwen4-primary`, and retains STARTED or BORROWED
ownership. Qwen4 uses the native Pi OpenAI-compatible stream transport against
the manifest's loopback endpoint. Before a request, the extension renders and
tokenizes the complete prompt, then caps output to both the request budget and
the remaining 131072-token context. It rechecks launcher ownership and host
limits during streaming. On `session_shutdown` it uses
`stop-owned-json --expected-profile PROFILE --expected-pid PID
--expected-start-ticks TICKS`. Only the exact session-started runtime can stop;
borrowed runtimes and replacement PIDs remain untouched. Historical GOLD
records remain archived and are not an active request or lifecycle controller.
Unknown, conflicting, or changed runtime identity fails closed. GPT-OSS cleanup
uses stable profile/PID ownership with two identity revalidations before stop.
`scripts/pi-local` also guarantees owned cleanup on exit. Neither path grants
arbitrary process termination.

## Command Protocol and safety

Project prompts live in `.pi/prompts/`. GLOBAL packaged Command Protocol
references must equal canonical `docs/command-protocol/` sources. `REVIEW` is a
workflow state; `CHECKPOINT` and `RECHECK` are controls. Adapters do not redefine
semantics or grant mutation authority.

Guard preserves current-main protected commands: Git mutations, selected
Brain writes, sudo, and recursive removal. Outside bounded execution it asks
for explicit one-command authorization interactively and blocks recognized
protected commands in non-interactive runs. In bounded execution, Governor
policy is enforced independently of confirmation. The guard is defense in
depth, not a shell parser or operating-system sandbox; obfuscated commands
still require normal review. Brain writes and Git mutations remain separately
authorized. Pi does not automatically persist learning or durable records.

## Qwen4 control functions (q4up / q4down)

The qualified fish functions live in the repository at
`integrations/fish/functions/q4up.fish` and
`integrations/fish/functions/q4down.fish`. They are the test source of truth;
the active copies under `~/.config/fish/functions/` are installed artifacts and
are never modified by tests or by CI.

Install or refresh them explicitly, from the repository root:

```bash
install -m 0644 integrations/fish/functions/q4up.fish ~/.config/fish/functions/q4up.fish
install -m 0644 integrations/fish/functions/q4down.fish ~/.config/fish/functions/q4down.fish
fish --no-config -n ~/.config/fish/functions/q4up.fish
fish --no-config -n ~/.config/fish/functions/q4down.fish
```

Installed functions differ from the repository copies only by machine-local
adaptation; the repository files pin the launcher reference
`~/Work/NeuralEngine/scripts/llm`. Runtime requirements are `fish` (4.x, for
`string match -r`, `switch`, and `$fish_pid`), `jq`, and the coreutils `mv`/`rm`.
CI installs `fish` and `jq` and runs the control tests with `--no-config`, an
isolated `HOME`/`XDG_CONFIG_HOME`, and a stub launcher, so no user fish
configuration and no real runtime is touched.

`tests/test_q4_control.py` loads the repository functions, fails when either
file is missing, and asserts one launcher reference per file before substituting
the stub.

### Evidence fixture provenance

`tests/fixtures/qwen4/engine-02b-argv.json` is a byte-for-byte copy
(SHA-256 `a262efaff99d90808b56f6d4cb154594a4759b6fedad94b389870f5f04111c0f`)
of the ENGINE-02B qualified argv capture
`/home/grzanka/Benchmarks/qwen4-mtp/ENGINE-02B/raw/argv.json`. The original
capture remains the historical provenance record and is not modified. The
manifest field `runtime.source_evidence` points at the repository-relative
fixture so tests do not depend on a machine-local benchmark path;
`test_qwen4_gufo_frozen_argv_matches_qualified_evidence` compares
`QWEN4_GUFO_QUALIFIED_ARGV` against it.
