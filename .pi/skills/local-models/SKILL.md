---
name: local-models
description: Switch among NeuralEngine's GENERAL, CODE, and GPT-OSS local models. Use before changing Pi's active local model.
---

# Local model lifecycle

Use `scripts/pi-local general -- PI_ARGS...` for GENERAL, REVIEWER and SEEK.
The manifest selects Qwen4 35B A3B UD-Q4_K_XL. Its Pi projection starts the
`qwen4-primary` profile through `scripts/llm` and tracks STARTED or BORROWED
ownership. SEEK remains read-only. Check the deployment with
`scripts/llm project-profile qwen4-primary`.

Use CODE (Nemotron Q5) for bounded coding work and GPT-OSS only for an
explicit PATCH request. Those paths retain their existing role runner and
Governor policy. VISION is UNFILLED/disabled. A conflicting or unverified
listener requires operator inspection.

The repository's `AGENTS.md` remains the project policy. Do not write to the Brain without separate explicit authorization.
