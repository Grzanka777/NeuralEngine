/** Manifest-derived Pi local routes and ownership-aware local runtime lifecycle. */
import { createHash } from "node:crypto";
import { chmodSync, existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { homedir } from "node:os";
import { fileURLToPath } from "node:url";
import type {
  ApiStreamSimpleFunction,
  SimpleStreamOptions,
  TranscriptContext,
} from "@earendil-works/pi-ai/compat";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

export const EXPECTED_API_VERSION = 1;
const RETIRED_QWEN3_CODER_ID =
  "/models/gguf/qwen3-coder-30b-a3b/Qwen3-Coder-30B-A3B-Instruct-UD-Q4_K_XL.gguf";
// Qualified prompt artifact; tests may point this at a byte-identical fixture.
// The SHA-256 pin below still gates whichever file is read.
const QWEN4_PROMPT = process.env.NEURALENGINE_QWEN4_SYSTEM_PROMPT
  ?? "/home/grzanka/Benchmarks/qwen4-mtp/GOD-MODE-04-PRODUCTION/FINAL-SYSTEM-PROMPT.md";
const QWEN4_PROMPT_SHA256 = "f4f8d0ee7bbc0a0d495f27c7b81c9e42ccd0fbee46df393c474416bc20044478";
const QWEN4_REQUEST_TIMEOUT_MS = 1_800_000;
const QWEN4_MONITOR_INTERVAL_MS = 10_000;
// Explicit Qwen4 reasoning profiles (TASK-007). The supported Pi interface is
// SimpleStreamOptions.reasoning (TASK-004 trace), with the payload's
// reasoning_effort as fallback when no option was passed. LOW/512 (LEGACY) is
// the production default; higher profiles are experimental and never
// qualified by selection alone. The selected budget is never silently
// reduced: insufficient answer room or context rejects the request instead.
export const QWEN4_ANSWER_RESERVE_TOKENS = 1024;
export const QWEN4_REASONING_PROFILES = {
  low: { profile: "LEGACY", effort: "low", budgetTokens: 512 },
  medium: { profile: "STANDARD", effort: "medium", budgetTokens: 2048 },
  high: { profile: "BALANCED", effort: "high", budgetTokens: 4096 },
  xhigh: { profile: "GOD MODE", effort: "xhigh", budgetTokens: 8192 },
} as const;
export type Qwen4ReasoningSelection = keyof typeof QWEN4_REASONING_PROFILES;
export type Qwen4ReasoningProfile = (typeof QWEN4_REASONING_PROFILES)[Qwen4ReasoningSelection];
export const QWEN4_WIRE_REASONING = QWEN4_REASONING_PROFILES.low;
const QWEN4_REASONING_LABEL =
  "reasoning=low/512(default),medium/2048,high/4096,xhigh/8192";

export function resolveQwen4ReasoningProfile(
  selectedEffort: unknown,
  payloadEffort: unknown,
): Qwen4ReasoningProfile {
  const normalize = (value: unknown): string | undefined =>
    value === undefined || value === null || value === "" ? undefined : String(value);
  const fromOption = normalize(selectedEffort);
  const fromPayload = normalize(payloadEffort);
  if (fromOption !== undefined && fromPayload !== undefined && fromOption !== fromPayload) {
    throw new Error(
      `Qwen4 reasoning selection is inconsistent: options.reasoning=${fromOption} ` +
      `contradicts payload reasoning_effort=${fromPayload}; refusing to guess`);
  }
  const effort = fromOption ?? fromPayload ?? QWEN4_WIRE_REASONING.effort;
  const profile = (QWEN4_REASONING_PROFILES as Record<string, Qwen4ReasoningProfile>)[effort];
  if (!profile) {
    throw new Error(
      `Unsupported Qwen4 reasoning selection: ${effort} ` +
      `(supported: low, medium, high, xhigh; omit the selection for default low/512)`);
  }
  return profile;
}

function assertQwen4AnswerReserve(payload: Record<string, unknown>, maxTokens: number): void {
  const budget = payload.reasoning_budget_tokens;
  if (budget === undefined) return;
  if (typeof budget !== "number" || !Number.isSafeInteger(budget) || budget < 0) {
    throw new Error("Qwen4 request has an invalid reasoning_budget_tokens");
  }
  if (budget + QWEN4_ANSWER_RESERVE_TOKENS > maxTokens) {
    throw new Error(
      `Qwen4 insufficient answer room: reasoning_budget_tokens=${budget} + ` +
      `${QWEN4_ANSWER_RESERVE_TOKENS}-token answer reserve > max_tokens=${maxTokens} ` +
      `after fitting prompt_tokens + max_tokens to the context window; ` +
      `refusing to silently reduce the selected reasoning budget`);
  }
}

export function buildQwen4Payload(payload: Record<string, unknown>, artifactPath: string,
  systemPrompt: string, maxOutputTokens: number,
  selectedEffort?: unknown): Record<string, unknown> {
  const sourceMessages = payload.messages;
  if (!Array.isArray(sourceMessages) || sourceMessages.length === 0) {
    throw new Error("Qwen4 requires non-empty Pi conversation history");
  }
  const requestedTokens = payload.max_tokens ?? maxOutputTokens;
  if (typeof requestedTokens !== "number" || !Number.isSafeInteger(requestedTokens)
    || requestedTokens < 1) {
    throw new Error(`Qwen4 output budget must be between 1 and ${maxOutputTokens}`);
  }
  const maxTokens = Math.min(requestedTokens, maxOutputTokens);
  const reasoningProfile = resolveQwen4ReasoningProfile(selectedEffort, payload.reasoning_effort);
  const incomingBudget = payload.reasoning_budget_tokens;
  if (incomingBudget !== undefined && incomingBudget !== reasoningProfile.budgetTokens) {
    throw new Error(
      `Qwen4 reasoning_budget_tokens=${String(incomingBudget)} contradicts selected ` +
      `${reasoningProfile.effort} profile budget ${reasoningProfile.budgetTokens}; ` +
      `refusing to silently change it`);
  }
  if (reasoningProfile.budgetTokens + QWEN4_ANSWER_RESERVE_TOKENS > maxTokens) {
    throw new Error(
      `Qwen4 reasoning selection ${reasoningProfile.profile} ` +
      `(${reasoningProfile.effort}/${reasoningProfile.budgetTokens}) requires ` +
      `max_tokens >= ${reasoningProfile.budgetTokens + QWEN4_ANSWER_RESERVE_TOKENS} ` +
      `(${QWEN4_ANSWER_RESERVE_TOKENS}-token answer reserve); effective ` +
      `max_tokens=${maxTokens} (manifest output limit ${maxOutputTokens})`);
  }
  const messages = sourceMessages as Array<Record<string, unknown>>;
  const first = messages[0];
  if (first.role === "system" && typeof first.content !== "string") {
    throw new Error("Qwen4 requires text Pi system instructions");
  }
  const requestMessages = first.role === "system"
    ? [{ ...first, content: `${first.content}\n\n${systemPrompt}` }, ...messages.slice(1)]
    : [{ role: "system", content: systemPrompt }, ...messages];
  return {
    ...payload,
    model: artifactPath,
    max_tokens: maxTokens,
    messages: requestMessages,
    temperature: 0,
    seed: 1234,
    reasoning_effort: reasoningProfile.effort,
    reasoning_budget_tokens: reasoningProfile.budgetTokens,
    chat_template_kwargs: { enable_thinking: true },
    cache_prompt: true,
    stream: true,
    stream_options: { include_usage: true },
    ...(payload.tools ? { parallel_tool_calls: false, tool_choice: payload.tool_choice ?? "auto" } : {}),
  };
}

async function postQwen4Json(
  endpoint: string,
  path: string,
  body: Record<string, unknown>,
  signal: AbortSignal,
  fetcher: typeof fetch = globalThis.fetch,
): Promise<Record<string, unknown>> {
  const response = await fetcher(`${endpoint.replace(/\/v1$/, "")}${path}`, {
    method: "POST",
    headers: { "content-type": "application/json", accept: "application/json" },
    body: JSON.stringify(body),
    signal,
    redirect: "error",
  });
  if (!response.ok) throw new Error(`Qwen4 ${path} failed with HTTP ${response.status}`);
  const value: unknown = await response.json();
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new Error(`Qwen4 ${path} returned invalid JSON`);
  }
  return value as Record<string, unknown>;
}

export async function fitQwen4Payload(
  payload: Record<string, unknown>,
  endpoint: string,
  contextWindow: number,
  signal: AbortSignal,
  fetcher: typeof fetch = globalThis.fetch,
): Promise<{ payload: Record<string, unknown>; promptTokens: number }> {
  const helperEndpoint = endpoint.replace(/\/v1$/, "");
  if (helperEndpoint === endpoint) throw new Error("Qwen4 API endpoint must end in /v1");
  const rendered = await postQwen4Json(helperEndpoint, "/apply-template", payload, signal, fetcher);
  if (typeof rendered.prompt !== "string") throw new Error("Qwen4 template response has no prompt");
  const tokenized = await postQwen4Json(helperEndpoint, "/tokenize", {
    content: rendered.prompt,
    add_special: true,
    parse_special: true,
  }, signal, fetcher);
  if (!Array.isArray(tokenized.tokens) || !tokenized.tokens.every(Number.isSafeInteger)) {
    throw new Error("Qwen4 tokenizer response has no valid token array");
  }
  const promptTokens = tokenized.tokens.length;
  const available = contextWindow - promptTokens;
  if (available < 1) throw new Error(`Qwen4 request exceeds ${contextWindow}-token context`);
  const requested = payload.max_tokens;
  if (typeof requested !== "number" || !Number.isSafeInteger(requested) || requested < 1) {
    throw new Error("Qwen4 request has an invalid output budget");
  }
  const fittedMaxTokens = Math.min(requested, available);
  assertQwen4AnswerReserve(payload, fittedMaxTokens);
  return { payload: { ...payload, max_tokens: fittedMaxTokens }, promptTokens };
}

export async function fitGufoPayload(
  payload: Record<string, unknown>,
  endpoint: string,
  contextWindow: number,
  signal: AbortSignal,
  fetcher: typeof fetch = globalThis.fetch,
): Promise<{ payload: Record<string, unknown>; promptTokens: number }> {
  if (!endpoint.endsWith("/v1")) throw new Error("Qwen4 API endpoint must end in /v1");
  const counted = await postQwen4Json(
    endpoint, "/v1/chat/completions/input_tokens", payload, signal, fetcher,
  );
  const promptTokens = counted.input_tokens;
  const requested = payload.max_tokens;
  if (typeof promptTokens !== "number" || !Number.isSafeInteger(promptTokens) || promptTokens < 0) {
    throw new Error("Gufo token count response has no valid input_tokens");
  }
  if (typeof requested !== "number" || !Number.isSafeInteger(requested) || requested < 1) {
    throw new Error("Qwen4 request has an invalid output budget");
  }
  const available = contextWindow - promptTokens;
  if (available < 1) throw new Error(`Qwen4 request exceeds ${contextWindow}-token context`);
  const fittedMaxTokens = Math.min(requested, available);
  assertQwen4AnswerReserve(payload, fittedMaxTokens);
  return { payload: { ...payload, max_tokens: fittedMaxTokens }, promptTokens };
}

function saveQwen4RequestEvidence(requestNumber: number, body: string, url: string,
  promptTokens: number): { bodyPath: string; metadataPath: string } | null {
  const configured = process.env.NEURALENGINE_QWEN4_EVIDENCE_DIR;
  if (!configured) return null;
  const root = resolve(configured);
  mkdirSync(root, { recursive: true, mode: 0o700 });
  chmodSync(root, 0o700);
  const prefix = join(root, `request-${String(requestNumber).padStart(2, "0")}-${Date.now()}`);
  const bodyPath = `${prefix}.request.json`;
  const metadataPath = `${prefix}.meta.json`;
  writeFileSync(bodyPath, body, { mode: 0o600, flag: "wx" });
  writeFileSync(metadataPath, `${JSON.stringify({
    method: "POST", url, request_sha256: createHash("sha256").update(body).digest("hex"),
    recorded_at: new Date().toISOString(), prompt_tokens: promptTokens, response_status: null,
  }, null, 2)}\n`, { mode: 0o600, flag: "wx" });
  return { bodyPath, metadataPath };
}

function captureQwen4Response(response: Response,
  evidence: { bodyPath: string; metadataPath: string } | null): Response {
  if (!evidence || !response.body) return response;
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  const metadata = JSON.parse(readFileSync(evidence.metadataPath, "utf8")) as Record<string, unknown>;
  metadata.response_status = response.status;
  metadata.response_headers = Object.fromEntries(response.headers.entries());
  writeFileSync(evidence.metadataPath, `${JSON.stringify(metadata, null, 2)}\n`, { mode: 0o600 });
  const body = new ReadableStream<Uint8Array>({
    async pull(controller) {
      try {
        const part = await reader.read();
        if (part.done) {
          writeFileSync(evidence.bodyPath.replace(/\.request\.json$/, ".response.sse"), Buffer.concat(
            chunks.map((chunk) => Buffer.from(chunk)),
          ), { mode: 0o600, flag: "wx" });
          controller.close();
        } else {
          chunks.push(part.value);
          controller.enqueue(part.value);
        }
      } catch (error) {
        controller.error(error);
      }
    },
    async cancel(reason) {
      await reader.cancel(reason);
      writeFileSync(evidence.bodyPath.replace(/\.request\.json$/, ".response.sse"), Buffer.concat(
        chunks.map((chunk) => Buffer.from(chunk)),
      ), { mode: 0o600, flag: "wx" });
    },
  });
  return new Response(body, { status: response.status, statusText: response.statusText,
    headers: response.headers });
}

type Manifest = {
  runtime_profiles: Record<string, {
    legacy_identity: string;
    model_ref: string;
    endpoint: { host: string; port: number; path: string };
    context_layers: { client_effective_ctx: number };
    max_output_tokens: number | null;
    selection_status?: string;
    runtime?: { engine?: string };
  }>;
  models: Record<string, {
    model_id: string;
    artifact_path: string;
    display_name: string;
    kind: string;
  }>;
  clients: {
    pi: {
      local_profiles: string[];
      role_profiles: Record<string, string>;
      provider: string;
      api: "openai-completions";
    };
  };
};

export interface SwitchJsonDoc {
  api_version: 1;
  operation: "switch";
  ownership: "STARTED" | "BORROWED";
  profile: string;
  pid: number;
  process_start_ticks: number;
  endpoint: string;
  safety_policy?: string;
  policy_transition_sha256?: string;
}

export interface VerifyJsonDoc {
  api_version: 1;
  operation: "verify";
  result: "VERIFIED";
  profile: string;
  pid: number;
  process_start_ticks: number;
  endpoint: string;
  safety_policy?: string;
  policy_transition_sha256?: string;
}

export interface StopOwnedJsonDoc {
  api_version: 1;
  operation: "stop_owned";
  result: "STOPPED" | "NOT_OWNED_OR_REPLACED";
  profile: string;
  pid: number;
  process_start_ticks: number;
}

interface LifecycleState {
  profile: string;
  logicalRole: string;
  pid: number;
  processStartTicks: number;
  endpoint: string;
  ownership: "STARTED" | "BORROWED";
  policyTransitionSha256: string | null;
  projectRoot: string;
  selectionGeneration: number;
}

type StopOwnedResult =
  | { ok: true; result: "STOPPED" | "BORROWED_NO_STOP" }
  | { ok: false; error: string };

function reportFailure(ctx: ExtensionContext, message: string): void {
  // Normal interactive shutdown stops the TUI before awaiting extension hooks.
  // stderr remains visible then, and is also the diagnostic path without UI.
  console.error(message);
  if (ctx.hasUI) {
    ctx.ui.notify(message, "error");
    ctx.ui.setStatus("neuralengine-local-lifecycle", `❌ ${message}`);
  }
}

interface LocalSelection {
  profileName: string;
  modelId: string;
  logicalRole: string;
}

export function logicalRoleForProfile(manifest: Manifest, profileName: string): string {
  const role = Object.entries(manifest.clients.pi.role_profiles).find(
    ([, mappedProfile]) => mappedProfile === profileName,
  )?.[0];
  if (role) return role;
  if (profileName === "current-qwen36") return "OPTIONAL QWEN3.6";
  return "OPTIONAL LOCAL MODEL";
}

function findManifest(): string {
  const explicit = process.env.NEURALENGINE_MANIFEST;
  if (explicit) return resolve(explicit);

  const starts = [
    dirname(fileURLToPath(import.meta.url)),
    resolve(homedir(), "Work", "NeuralEngine"),
    resolve(homedir(), "work", "NeuralEngine"),
  ];
  const visited = new Set<string>();
  for (const start of starts) {
    let current = start;
    while (!visited.has(current)) {
      visited.add(current);
      const candidate = join(current, "llm-manifest.json");
      if (existsSync(candidate)) return candidate;
      const parent = dirname(current);
      if (parent === current) break;
      current = parent;
    }
  }

  throw new Error("NeuralEngine local model manifest was not found");
}

function loadManifest(): { path: string; value: Manifest } {
  const path = findManifest();
  return { path, value: JSON.parse(readFileSync(path, "utf8")) as Manifest };
}

function findLocalSelection(manifest: Manifest, provider: string, modelId: string): LocalSelection | null {
  if (provider !== manifest.clients.pi.provider) return null;
  for (const profileName of manifest.clients.pi.local_profiles) {
    const profile = manifest.runtime_profiles[profileName];
    const model = profile && manifest.models[profile.model_ref];
    if (profile && model && model.model_id === modelId) {
      return { profileName, modelId, logicalRole: logicalRoleForProfile(manifest, profileName) };
    }
  }
  return null;
}

export function projectLocalModels(manifest: Manifest) {
  const contract = manifest.clients.pi;
  return contract.local_profiles.map((profileName) => {
    const profile = manifest.runtime_profiles[profileName];
    const model = profile && manifest.models[profile.model_ref];
    if (!profile || !model) throw new Error(`Manifest route is incomplete for ${profileName}`);
    const { host, port, path } = profile.endpoint;
    if (
      host !== "127.0.0.1" || path !== "/v1" || !Number.isInteger(port) || port < 1 || port > 65535 ||
      model.kind !== "chat" || contract.api !== "openai-completions" ||
      !Number.isSafeInteger(profile.context_layers.client_effective_ctx) ||
      profile.context_layers.client_effective_ctx < 1
    ) throw new Error(`Unsafe Pi local route: ${profileName}`);
    // Pi's catalog renderer requires a numeric field. Zero is a deliberate
    // no-cap sentinel: the OpenAI adapter omits max_tokens when it is falsy.
    const maxTokens = profile.max_output_tokens ?? 0;
    const logicalRole = logicalRoleForProfile(manifest, profileName);
    const wireReasoning = profileName === "qwen4-primary" ? ` | ${QWEN4_REASONING_LABEL}` : "";
    return {
      type: "chat" as const,
      id: model.model_id,
      name: `${logicalRole} | profile=${profileName}${wireReasoning} | legacy=${profile.legacy_identity}: ${model.display_name}`
        + (profile.selection_status ? ` (${profile.selection_status})` : ""),
      api: contract.api,
      baseUrl: `http://${host}:${port}${path}`,
      input: ["text"] as ("text" | "image")[],
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      reasoning: profileName === "qwen4-primary",
      ...(profileName === "qwen4-primary" ? { compat: {
        supportsDeveloperRole: false,
        supportsStore: false,
        supportsReasoningEffort: true,
        thinkingFormat: "openai" as const,
        maxTokensField: "max_tokens" as const,
      } } : {}),
      ...(profileName === "qwen4-primary" ? { thinkingLevelMap: { xhigh: "xhigh" } } : {}),
      contextWindow: profile.context_layers.client_effective_ctx,
      maxTokens,
    };
  });
}

type LocalProjectionConfig = {
  manifestPath: string;
  manifest: Manifest;
  provider: string;
  models: ReturnType<typeof projectLocalModels>;
  projectRoot: string;
  localProfileName: string;
  localProfile: Manifest["runtime_profiles"][string];
  localModel: Manifest["models"][string];
  systemPrompt: string;
  localEndpoint: string;
};

function loadLocalProjectionConfig(): LocalProjectionConfig {
  const { path: manifestPath, value: manifest } = loadManifest();
  const provider = manifest.clients.pi.provider;
  const models = projectLocalModels(manifest);
  const projectRoot = dirname(manifestPath);
  const localProfileName = manifest.clients.pi.role_profiles.GENERAL;
  if (!localProfileName || models.length !== 1
    || manifest.clients.pi.local_profiles[0] !== localProfileName) {
    throw new Error("Manifest must project exactly one GENERAL route");
  }
  const localProfile = manifest.runtime_profiles[localProfileName];
  const localModel = localProfile && manifest.models[localProfile.model_ref];
  if (!localProfile || !localModel) throw new Error("Manifest GENERAL route is incomplete");
  const systemPrompt = localProfileName === "qwen4-primary"
    ? readFileSync(QWEN4_PROMPT, "utf8") : "";
  if (localProfileName === "qwen4-primary"
    && createHash("sha256").update(systemPrompt).digest("hex") !== QWEN4_PROMPT_SHA256) {
    throw new Error("Qualified GOD MODE system prompt is missing or changed");
  }
  const localEndpoint = `http://${localProfile.endpoint.host}:${localProfile.endpoint.port}`
    + localProfile.endpoint.path;
  return {
    manifestPath, manifest, provider, models, projectRoot, localProfileName,
    localProfile, localModel, systemPrompt, localEndpoint,
  };
}

export function parseSwitchJson(stdout: string): SwitchJsonDoc {
  let value: unknown;
  try {
    value = JSON.parse(stdout.trim());
  } catch {
    throw new Error(`switch-json: malformed JSON response: ${stdout.slice(0, 200)}`);
  }
  if (typeof value !== "object" || value === null) {
    throw new Error("switch-json: expected JSON object");
  }
  const doc = value as Record<string, unknown>;
  if (doc.api_version !== EXPECTED_API_VERSION) {
    throw new Error(`switch-json: unsupported api_version ${String(doc.api_version)}`);
  }
  if (doc.operation !== "switch") throw new Error(`switch-json: unexpected operation ${String(doc.operation)}`);
  if (doc.ownership !== "STARTED" && doc.ownership !== "BORROWED") {
    throw new Error(`switch-json: invalid ownership value ${String(doc.ownership)}`);
  }
  if (typeof doc.profile !== "string" || doc.profile.length === 0) {
    throw new Error("switch-json: missing or empty profile");
  }
  if (typeof doc.pid !== "number" || !Number.isSafeInteger(doc.pid) || doc.pid <= 0) {
    throw new Error(`switch-json: invalid pid ${String(doc.pid)}`);
  }
  if (typeof doc.process_start_ticks !== "number"
    || !Number.isSafeInteger(doc.process_start_ticks) || doc.process_start_ticks <= 0) {
    throw new Error("switch-json: missing process start identity");
  }
  if (typeof doc.endpoint !== "string" || doc.endpoint.length === 0) {
    throw new Error("switch-json: missing or empty endpoint");
  }
  return doc as SwitchJsonDoc;
}

export function parseVerifyJson(stdout: string): VerifyJsonDoc {
  let value: unknown;
  try {
    value = JSON.parse(stdout.trim());
  } catch {
    throw new Error(`verify-json: malformed JSON response: ${stdout.slice(0, 200)}`);
  }
  if (typeof value !== "object" || value === null) {
    throw new Error("verify-json: expected JSON object");
  }
  const doc = value as Record<string, unknown>;
  if (doc.api_version !== EXPECTED_API_VERSION || doc.operation !== "verify"
    || doc.result !== "VERIFIED") {
    throw new Error("verify-json: receipt is not a verified lifecycle identity");
  }
  if (typeof doc.profile !== "string" || doc.profile.length === 0
    || typeof doc.pid !== "number" || !Number.isSafeInteger(doc.pid) || doc.pid <= 0
    || typeof doc.process_start_ticks !== "number"
    || !Number.isSafeInteger(doc.process_start_ticks) || doc.process_start_ticks <= 0
    || typeof doc.endpoint !== "string" || doc.endpoint.length === 0) {
    throw new Error("verify-json: missing exact process/endpoint fields");
  }
  return doc as VerifyJsonDoc;
}

export function parseStopOwnedJson(stdout: string): StopOwnedJsonDoc {
  let value: unknown;
  try {
    value = JSON.parse(stdout.trim());
  } catch {
    throw new Error(`stop-owned-json: malformed JSON response: ${stdout.slice(0, 200)}`);
  }
  if (typeof value !== "object" || value === null) {
    throw new Error("stop-owned-json: expected JSON object");
  }
  const doc = value as Record<string, unknown>;
  if (doc.api_version !== EXPECTED_API_VERSION) {
    throw new Error(`stop-owned-json: unsupported api_version ${String(doc.api_version)}`);
  }
  if (doc.operation !== "stop_owned") {
    throw new Error(`stop-owned-json: unexpected operation ${String(doc.operation)}`);
  }
  if (doc.result !== "STOPPED" && doc.result !== "NOT_OWNED_OR_REPLACED") {
    throw new Error(`stop-owned-json: unexpected result ${String(doc.result)}`);
  }
  if (typeof doc.profile !== "string" || doc.profile.length === 0
    || typeof doc.pid !== "number" || !Number.isSafeInteger(doc.pid) || doc.pid <= 0) {
    throw new Error("stop-owned-json: missing ownership fields");
  }
  if (typeof doc.process_start_ticks !== "number"
    || !Number.isSafeInteger(doc.process_start_ticks) || doc.process_start_ticks <= 0) {
    throw new Error("stop-owned-json: missing process start identity");
  }
  return doc as StopOwnedJsonDoc;
}

async function stopOwned(
  pi: ExtensionAPI,
  state: LifecycleState,
  ctx: ExtensionContext,
): Promise<StopOwnedResult> {
  if (state.ownership !== "STARTED") return { ok: true, result: "BORROWED_NO_STOP" };
  try {
    const result = await pi.exec(
      join(state.projectRoot, "scripts", "llm"),
      [
        "stop-owned-json",
        "--expected-profile", state.profile,
        "--expected-pid", String(state.pid),
        "--expected-start-ticks", String(state.processStartTicks),
      ],
      { cwd: state.projectRoot, timeout: 120_000 },
    );
    if (result.code !== 0) {
      throw new Error(result.stderr || result.stdout || "unknown stop-owned-json failure");
    }
    const doc = parseStopOwnedJson(result.stdout);
    if (doc.profile !== state.profile || doc.pid !== state.pid
      || doc.process_start_ticks !== state.processStartTicks) {
      throw new Error("stop-owned-json: process identity does not match the tracked receipt");
    }
    // NOT_OWNED_OR_REPLACED includes absence AND replacement; it is not a
    // sanctioned ALREADY_STOPPED receipt and must not authorize another start.
    if (doc.result !== "STOPPED") throw new Error(`stop-owned-json: ${doc.result}`);
    if (ctx.hasUI) ctx.ui.setStatus("neuralengine-local-lifecycle", undefined);
    return { ok: true, result: "STOPPED" };
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error);
    const message = `Local runtime cleanup failed: profile=${state.profile} pid=${state.pid}: ${detail}`;
    reportFailure(ctx, message);
    return { ok: false, error: message };
  }
}

export function streamWithPayloadAdmission(
  stockStreamSimple: ApiStreamSimpleFunction,
  model: Parameters<ApiStreamSimpleFunction>[0],
  context: TranscriptContext,
  options: SimpleStreamOptions | undefined,
  admit: (selected: Parameters<ApiStreamSimpleFunction>[0], payload: unknown) => Promise<void>,
) {
  const existingOnPayload = options?.onPayload;
  return stockStreamSimple(model, context, {
    ...options,
    onPayload: async (payload, selected) => {
      let effectivePayload: unknown = payload;
      let replacement: typeof payload | undefined;
      if (existingOnPayload) {
        replacement = await existingOnPayload(payload, selected);
        if (replacement !== undefined) effectivePayload = replacement;
      }
      await admit(selected, effectivePayload);
      return replacement;
    },
  });
}

export function registerLocalModelProjection(
  pi: ExtensionAPI,
  stockStreamSimple: ApiStreamSimpleFunction,
): void {
  let config: LocalProjectionConfig;
  try {
    config = loadLocalProjectionConfig();
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error);
    console.warn(`NeuralEngine local provider disabled: ${detail}`);
    return;
  }
  const {
    manifest, provider, models, projectRoot, localProfileName,
    localProfile, localModel, systemPrompt, localEndpoint,
  } = config;
  const gufo = localProfile.runtime?.engine === "gufo";
  let state: LifecycleState | null = null;
  let selectedModel: { provider: string; id: string } | null = null;
  let shutdownDone = false;
  let closing = false;
  let generation = 0;
  let ownershipUnknown = false;
  let qwen4RequestInFlight = false;
  let qwen4RequestNumber = 0;
  let pending: Promise<void> = Promise.resolve();

  function assertLocalAdmission(
    selected: Parameters<ApiStreamSimpleFunction>[0],
    payload: unknown,
    model: Parameters<ApiStreamSimpleFunction>[0],
    requestGeneration: number,
    receipt: LifecycleState | null,
  ): void {
    const payloadModel = typeof payload === "object" && payload !== null
      ? (payload as Record<string, unknown>).model
      : undefined;
    const expectedSelection = { provider, id: localModel.model_id };
    if (model.provider !== provider || model.id !== localModel.model_id
      || model.api !== manifest.clients.pi.api || model.baseUrl !== localEndpoint
      || selected.provider !== provider || selected.id !== localModel.model_id
      || selected.api !== manifest.clients.pi.api || selected.baseUrl !== localEndpoint
      || payloadModel !== (localProfileName === "qwen4-primary"
        ? gufo ? "qwen4" : localModel.artifact_path : localModel.model_id)
      || !selectedModel || selectedModel.provider !== expectedSelection.provider
      || selectedModel.id !== expectedSelection.id
      || requestGeneration !== generation || closing || shutdownDone || ownershipUnknown
      || !receipt || receipt !== state || receipt.selectionGeneration !== requestGeneration
      || receipt.profile !== localProfile.legacy_identity || receipt.endpoint !== localEndpoint
      || !Number.isSafeInteger(receipt.pid) || receipt.pid <= 0
      || !Number.isSafeInteger(receipt.processStartTicks) || receipt.processStartTicks <= 0
      || (receipt.ownership !== "STARTED" && receipt.ownership !== "BORROWED")) {
      throw new Error("Local Qwen request denied: selected model or lifecycle receipt is not current");
    }
  }

  async function verifyLocalAdmission(
    model: Parameters<ApiStreamSimpleFunction>[0],
    selected: Parameters<ApiStreamSimpleFunction>[0],
    payload: unknown,
    requestGeneration: number,
    receipt: LifecycleState | null,
  ): Promise<void> {
    assertLocalAdmission(selected, payload, model, requestGeneration, receipt);
    if (!receipt) throw new Error("Local Qwen request denied: lifecycle receipt is absent");
    const result = await pi.exec(
      join(projectRoot, "scripts", "llm"),
      [
        "verify-json",
        "--expected-profile", receipt.profile,
        "--expected-pid", String(receipt.pid),
        "--expected-start-ticks", String(receipt.processStartTicks),
      ],
      { cwd: projectRoot, timeout: 15_000 },
    );
    if (result.code !== 0) {
      throw new Error(result.stderr || result.stdout || "verify-json did not confirm readiness");
    }
    const verified = parseVerifyJson(result.stdout);
    if (verified.profile !== receipt.profile || verified.pid !== receipt.pid
      || verified.process_start_ticks !== receipt.processStartTicks
      || verified.endpoint !== localEndpoint
      || (localProfileName === "qwen4-primary"
        && receipt.policyTransitionSha256 !== null
        && verified.policy_transition_sha256 !== receipt.policyTransitionSha256)) {
      throw new Error("Local Qwen request denied: canonical verification receipt does not match selection");
    }
    assertLocalAdmission(selected, payload, model, requestGeneration, receipt);
  }

  pi.registerProvider(provider, {
    name: "NeuralEngine local models",
    api: manifest.clients.pi.api,
    baseUrl: models[0].baseUrl,
    apiKey: "local-not-metered",
    models,
    streamSimple: (model, context, options) => {
      if (model.provider === provider && model.id === localModel.model_id) {
        const requestGeneration = generation;
        const receipt = state;
        if (localProfileName === "qwen4-primary") {
          let admitted: { body: string; promptTokens: number } | undefined;
          return streamWithPayloadAdmission(
            stockStreamSimple,
            model,
            context,
            {
              ...options,
              maxRetries: 0,
              timeoutMs: QWEN4_REQUEST_TIMEOUT_MS,
              onPayload: async (raw, selected) => {
                const replacement = await options?.onPayload?.(raw, selected);
                const source = (replacement ?? raw) as Record<string, unknown>;
                const requestedBudget = options?.onPayload
                  ? source.max_tokens ?? options.maxTokens ?? models[0].maxTokens
                  : options?.maxTokens ?? models[0].maxTokens;
                const candidate = buildQwen4Payload(
                  { ...source, max_tokens: requestedBudget },
                  gufo ? "qwen4" : localModel.artifact_path, systemPrompt, models[0].maxTokens,
                  options?.reasoning,
                );
                if (gufo) delete candidate.cache_prompt;
                await verifyLocalAdmission(model, selected, candidate, requestGeneration, receipt);
                const fitted = await (gufo ? fitGufoPayload : fitQwen4Payload)(
                  candidate, localEndpoint,
                  localProfile.context_layers.client_effective_ctx,
                  options?.signal
                    ? AbortSignal.any([options.signal, AbortSignal.timeout(30_000)])
                    : AbortSignal.timeout(30_000),
                );
                admitted = { body: JSON.stringify(fitted.payload), promptTokens: fitted.promptTokens };
                return fitted.payload;
              },
              fetch: async (input, init) => {
                const request = new Request(input, { ...init, redirect: "error" });
                const body = await request.clone().text();
                if (request.url !== localEndpoint + "/chat/completions" || request.method !== "POST"
                  || !admitted || body !== admitted.body || qwen4RequestInFlight) {
                  throw new Error("Qwen4 native transport refused a changed, concurrent or misrouted request");
                }
                const payload = JSON.parse(body) as Record<string, unknown>;
                assertLocalAdmission(model, payload, model, requestGeneration, receipt);
                const requestNumber = ++qwen4RequestNumber;
                const evidence = saveQwen4RequestEvidence(
                  requestNumber, body, request.url, admitted.promptTokens,
                );
                admitted = undefined;
                qwen4RequestInFlight = true;
                const requestAbort = new AbortController();
                const originalSignal = request.signal;
                const propagateAbort = () => requestAbort.abort(originalSignal.reason);
                if (originalSignal.aborted) propagateAbort();
                else originalSignal.addEventListener("abort", propagateAbort, { once: true });
                let monitorFailure: Error | undefined;
                let checking = false;
                let finished = false;
                let timer: ReturnType<typeof setInterval> | undefined;
                let deadline: ReturnType<typeof setTimeout> | undefined;
                const cleanup = () => {
                  if (finished) return;
                  finished = true;
                  if (timer) clearInterval(timer);
                  if (deadline) clearTimeout(deadline);
                  originalSignal.removeEventListener("abort", propagateAbort);
                  qwen4RequestInFlight = false;
                };
                const failRequest = async (reason: unknown) => {
                  if (finished || monitorFailure) return;
                  monitorFailure = reason instanceof Error ? reason : new Error(String(reason));
                  requestAbort.abort(monitorFailure);
                  ownershipUnknown = true;
                  const stopped = receipt ? await stopOwned(pi, receipt, ctx) : null;
                  if (stopped?.ok && receipt?.ownership === "STARTED") state = null;
                  reportFailure(ctx, `Qwen4 request stopped: ${monitorFailure.message}`);
                };
                const poll = async () => {
                  if (finished || checking || originalSignal.aborted) return;
                  checking = true;
                  try {
                    await verifyLocalAdmission(model, model, payload, requestGeneration, receipt);
                  } catch (error) {
                    await failRequest(error);
                  } finally {
                    checking = false;
                  }
                };
                timer = setInterval(() => { void poll(); }, QWEN4_MONITOR_INTERVAL_MS);
                deadline = setTimeout(() => {
                  void failRequest(new Error("Qwen4 request exceeded its 30-minute bound"));
                }, QWEN4_REQUEST_TIMEOUT_MS);
                try {
                  const response = await globalThis.fetch(request, {
                    redirect: "error", signal: requestAbort.signal,
                  });
                  const captured = captureQwen4Response(response, evidence);
                  if (!captured.body) {
                    if (captured.status >= 500) await failRequest(
                      new Error(`Qwen4 local API failed with HTTP ${captured.status}`),
                    );
                    cleanup();
                    return captured;
                  }
                  const reader = captured.body.getReader();
                  const monitoredBody = new ReadableStream<Uint8Array>({
                    async pull(controller) {
                      try {
                        const part = await reader.read();
                        if (part.done) {
                          if (captured.status >= 500) await failRequest(
                            new Error(`Qwen4 local API failed with HTTP ${captured.status}`),
                          );
                          if (monitorFailure) throw monitorFailure;
                          cleanup();
                          controller.close();
                        } else controller.enqueue(part.value);
                      } catch (error) {
                        cleanup();
                        controller.error(monitorFailure ?? error);
                      }
                    },
                    async cancel(reason) {
                      cleanup();
                      await reader.cancel(reason);
                    },
                  });
                  return new Response(monitoredBody, {
                    status: captured.status, statusText: captured.statusText,
                    headers: captured.headers,
                  });
                } catch (error) {
                  if (!originalSignal.aborted && !monitorFailure) {
                    await failRequest(new Error(`Qwen4 native request failed: ${String(error)}`));
                  }
                  cleanup();
                  throw monitorFailure ?? error;
                }
              },
            },
            (selected, payload) => verifyLocalAdmission(
              model, selected, payload, requestGeneration, receipt,
            ),
          );
        }
        return streamWithPayloadAdmission(
          stockStreamSimple,
          model,
          context,
          {
            ...options,
            fetch: (input, init) => {
              const url = input instanceof Request ? input.url : String(input);
              if (url !== localEndpoint + "/chat/completions") {
                throw new Error("Local Qwen request denied: transport URL differs from the manifest");
              }
              return (options?.fetch ?? globalThis.fetch)(input, { ...init, redirect: "error" });
            },
          },
          (selected, payload) => verifyLocalAdmission(
            model, selected, payload, requestGeneration, receipt,
          ),
        );
      }
      if (model.provider === provider && model.id === RETIRED_QWEN3_CODER_ID) {
        return streamWithPayloadAdmission(
          stockStreamSimple, model, context, options,
          async () => { throw new Error("Retired Qwen3-Coder selector is denied"); },
        );
      }
      throw new Error("Unrecognized NeuralEngine local provider route");
    },
  });

  function enqueue(action: () => Promise<void>, ctx: ExtensionContext): Promise<void> {
    const next = pending.then(action);
    pending = next.catch((error) => {
      reportFailure(ctx, `Local runtime lifecycle failed: ${String(error)}`);
    });
    return pending;
  }

  async function selectModel(
    model: { provider: string; id: string },
    ctx: ExtensionContext,
  ): Promise<void> {
    if (ownershipUnknown) {
      reportFailure(ctx, "Local runtime ownership unknown; operator cleanup required before another start");
      return;
    }
    const selection = findLocalSelection(manifest, model.provider, model.id);
    const previous = state;
    if (selection && previous && previous.profile === manifest.runtime_profiles[selection.profileName]?.legacy_identity) {
      previous.selectionGeneration = generation;
      return;
    }

    if (previous?.ownership === "BORROWED") {
      if (ctx.hasUI) {
        if (selection) ctx.ui.notify("A borrowed local runtime is active; refusing to replace it", "warning");
        ctx.ui.setStatus("neuralengine-local-lifecycle", "⚠️ borrowed runtime preserved");
      }
      return;
    }

    if (previous && !(await stopOwned(pi, previous, ctx)).ok) {
      return;
    }
    state = null;
    if (!selection) {
      if (ctx.hasUI) {
        ctx.ui.setStatus(
          "neuralengine-local-lifecycle",
          `⛅ ${model.provider}/${model.id} (no local runtime)`,
        );
      }
      return;
    }

    if (ctx.hasUI) {
      ctx.ui.setStatus(
        "neuralengine-local-lifecycle",
        `⏳ starting ${selection.logicalRole} (profile=${selection.profileName})`,
      );
    }
    let doc: SwitchJsonDoc;
    try {
      const result = await pi.exec(
        join(projectRoot, "scripts", "llm"),
        ["switch-json", selection.profileName],
        { cwd: projectRoot, timeout: 240_000 },
      );
      if (result.code !== 0) {
        throw new Error(result.stderr || result.stdout || "unknown switch-json failure");
      }
      doc = parseSwitchJson(result.stdout);
      const expected = manifest.runtime_profiles[selection.profileName];
      const { host, port, path } = expected.endpoint;
      if (doc.profile !== expected.legacy_identity || doc.endpoint !== `http://${host}:${port}${path}`) {
        throw new Error("switch-json: profile/endpoint does not match requested manifest route");
      }
    } catch (error) {
      // The launcher may have started a process before failing to return a
      // trustworthy ownership receipt. Never guess a PID or borrow it on retry.
      ownershipUnknown = true;
      reportFailure(ctx, `Local runtime start failed; ownership unknown; operator cleanup required: ${String(error)}`);
      return;
    }
    state = {
      profile: doc.profile,
      logicalRole: selection.logicalRole,
      pid: doc.pid,
      processStartTicks: doc.process_start_ticks,
      endpoint: doc.endpoint,
      ownership: doc.ownership,
      policyTransitionSha256: doc.policy_transition_sha256 ?? null,
      projectRoot,
      selectionGeneration: generation,
    };
    if (ctx.hasUI) {
      const label = doc.ownership === "STARTED" ? "started" : "borrowed";
      ctx.ui.setStatus(
        "neuralengine-local-lifecycle",
        `${doc.ownership === "STARTED" ? "🟢" : "🔵"} ${selection.logicalRole} `
          + `(profile=${selection.profileName}, legacy=${doc.profile}) pid=${doc.pid} (${label})`,
      );
    }
  }

  pi.on("session_start", async (_event, ctx) => {
    closing = false;
    const selected = ctx.model;
    selectedModel = selected ? { provider: selected.provider, id: selected.id } : null;
    const currentGeneration = ++generation;
    await enqueue(async () => {
      if (closing || currentGeneration !== generation) return;
      shutdownDone = false;
      if (selected) await selectModel(selected, ctx);
    }, ctx);
  });

  pi.on("model_select", async (event, ctx) => {
    if (closing) return;
    selectedModel = { provider: event.model.provider, id: event.model.id };
    const currentGeneration = ++generation;
    await enqueue(async () => {
      if (!closing && currentGeneration === generation) await selectModel(event.model, ctx);
    }, ctx);
  });

  pi.on("session_shutdown", async (_event, ctx) => {
    // Close admission immediately; wait for an in-flight switch to report its
    // owner before cleanup. Only a new session_start reopens admission.
    closing = true;
    selectedModel = null;
    ++generation;
    await enqueue(async () => {
      if (shutdownDone) return;
      if (ownershipUnknown) {
        reportFailure(ctx, "Local runtime ownership unknown at shutdown; operator cleanup required");
        return;
      }
      if (state && !(await stopOwned(pi, state, ctx)).ok) return;
      state = null;
      shutdownDone = true;
    }, ctx);
  });
}

export default async function localModelProjection(pi: ExtensionAPI): Promise<void> {
  const { streamSimple } = await import("@earendil-works/pi-ai/compat");
  registerLocalModelProjection(pi, streamSimple);
}
