"""Qwen4 Pi projection, native transport, context fitting and lifecycle tests."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXTENSION = ROOT / "integrations/pi/extensions/local-model-projection.ts"
PROMPT_FIXTURE = ROOT / "tests/fixtures/qwen4/FINAL-SYSTEM-PROMPT.md"


def run_node(
    script: str, evidence_dir: Path, manifest_path: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["node", "--input-type=module", "--experimental-strip-types", "-e", script],
        cwd=ROOT,
        env={
            **os.environ,
            "NEURALENGINE_MANIFEST": str(manifest_path or ROOT / "llm-manifest.json"),
            "NEURALENGINE_QWEN4_SYSTEM_PROMPT": str(PROMPT_FIXTURE),
            "NEURALENGINE_QWEN4_EVIDENCE_DIR": str(evidence_dir),
        },
        capture_output=True,
        text=True,
        check=False,
    )


def test_gufo_native_token_count_and_output_budget(tmp_path: Path) -> None:
    script = f"""
    import assert from "node:assert/strict";
    import {{ fitGufoPayload }} from {json.dumps(EXTENSION.as_uri())};
    const seen = [];
    const fetcher = async (url, init) => {{
      seen.push([url, JSON.parse(init.body)]);
      return new Response(JSON.stringify({{input_tokens:127224}}));
    }};
    const payload = {{model:"qwen4", messages:[{{role:"user",content:"x"}}],max_tokens:900}};
    const first = await fitGufoPayload(payload, "http://127.0.0.1:18086/v1", 131072,
      AbortSignal.timeout(1000), fetcher);
    assert.equal(first.promptTokens, 127224);
    assert.equal(first.payload.max_tokens, 900);
    const explicit = await fitGufoPayload({{...payload,max_tokens:1}},
      "http://127.0.0.1:18086/v1", 131072, AbortSignal.timeout(1000), fetcher);
    assert.equal(explicit.payload.max_tokens, 1);
    assert.equal(seen[0][0], "http://127.0.0.1:18086/v1/chat/completions/input_tokens");
    assert.deepEqual(seen[0][1], payload);
    await assert.rejects(() => fitGufoPayload(payload, "http://127.0.0.1:18086/v1", 127224,
      AbortSignal.timeout(1000), fetcher), /exceeds/);
    await assert.rejects(() => fitGufoPayload(payload, "http://127.0.0.1:18086/v1", 131072,
      AbortSignal.timeout(1000), async () => new Response("{{}}")), /input_tokens/);
    const withBudget = (tokens, maxTokens) => ({{
      model:"qwen4", messages:[{{role:"user",content:"x"}}], max_tokens:maxTokens,
      reasoning_budget_tokens:tokens,
    }});
    const counted = (count) => async () => new Response(JSON.stringify({{input_tokens:count}}));
    const boundary = await fitGufoPayload(withBudget(512, 8192),
      "http://127.0.0.1:18086/v1", 131072, AbortSignal.timeout(1000), counted(129536));
    assert.equal(boundary.payload.max_tokens, 1536);
    assert.ok(boundary.promptTokens + boundary.payload.max_tokens <= 131072);
    await assert.rejects(() => fitGufoPayload(withBudget(512, 8192),
      "http://127.0.0.1:18086/v1", 131072, AbortSignal.timeout(1000), counted(129537)),
      /insufficient answer room/);
    await assert.rejects(() => fitGufoPayload(withBudget(4096, 8192),
      "http://127.0.0.1:18086/v1", 131072, AbortSignal.timeout(1000), counted(127224)),
      /insufficient answer room/);
    const godBoundary = await fitGufoPayload(withBudget(8192, 16384),
      "http://127.0.0.1:18086/v1", 131072, AbortSignal.timeout(1000), counted(121856));
    assert.equal(godBoundary.payload.max_tokens, 9216);
    assert.equal(godBoundary.payload.reasoning_budget_tokens, 8192);
    await assert.rejects(() => fitGufoPayload(withBudget(8192, 16384),
      "http://127.0.0.1:18086/v1", 131072, AbortSignal.timeout(1000), counted(121857)),
      /insufficient answer room/);
    await assert.rejects(() => fitGufoPayload(withBudget("bad", 8192),
      "http://127.0.0.1:18086/v1", 131072, AbortSignal.timeout(1000), counted(1)),
      /invalid reasoning_budget_tokens/);
    """
    result = run_node(script, tmp_path)
    assert result.returncode == 0, f"Node harness failed:\n{result.stdout}\n{result.stderr}"


@pytest.mark.parametrize("gufo", [False, True])
def test_qwen4_native_transport_context_tools_evidence_and_lifecycle(
    tmp_path: Path, gufo: bool
) -> None:
    manifest_path = tmp_path / "llm-manifest.json"
    manifest = json.loads((ROOT / "llm-manifest.json").read_text())
    if gufo:
        manifest["runtime_profiles"]["qwen4-primary"]["runtime"]["engine"] = "gufo"
    else:
        manifest["runtime_profiles"]["qwen4-primary"]["runtime"] = dict(
            manifest["runtime_profiles"]["qwen4-gold-lean"]["runtime"]
        )
    manifest_path.write_text(json.dumps(manifest))
    script = f"""
    import assert from "node:assert/strict";
    import {{ readFileSync, readdirSync, statSync }} from "node:fs";
    import {{ createHash }} from "node:crypto";
    import {{
      buildQwen4Payload,
      projectLocalModels,
      registerLocalModelProjection,
    }} from {json.dumps(EXTENSION.as_uri())};

    const manifest = JSON.parse(readFileSync(process.env.NEURALENGINE_MANIFEST, "utf8"));
    const gufo = {json.dumps(gufo)};
    const profile = manifest.runtime_profiles["qwen4-primary"];
    const source = manifest.models[profile.model_ref];
    const endpoint = "http://127.0.0.1:18086/v1";
    const evidenceDir = process.env.NEURALENGINE_QWEN4_EVIDENCE_DIR;
    const model = {{...projectLocalModels(manifest)[0], provider:"neuralengine-local"}};
    assert.equal(model.id, "qwen4-35b-a3b-ud-q4-k-xl");
    assert.equal(model.contextWindow, 131072);
    assert.equal(model.maxTokens, 16384);
    assert.deepEqual(model.thinkingLevelMap, {{xhigh: "xhigh"}});
    assert.equal(model.reasoning, true);
    assert.ok(model.name.includes(
      "profile=qwen4-primary | reasoning=low/512(default),medium/2048,high/4096,xhigh/8192 |"));

    const prompt = readFileSync(
      {json.dumps(str(PROMPT_FIXTURE))}, "utf8"
    );
    const built = buildQwen4Payload({{
      model: source.model_id,
      messages: [{{role:"system",content:"Pi system"}},{{role:"user",content:"Task"}}],
      max_tokens: 2000,
    }}, source.artifact_path, prompt, 8192);
    assert.equal(built.max_tokens, 2000);
    assert.equal(built.reasoning_effort, "low");
    assert.equal(built.reasoning_budget_tokens, 512);
    assert.equal(built.messages[0].content, "Pi system\\n\\n" + prompt);
    const oversized = buildQwen4Payload({{
      model: source.model_id, messages:[{{role:"user",content:"x"}}], max_tokens:9000,
    }}, source.artifact_path, prompt, 8192);
    assert.equal(oversized.max_tokens, 8192);
    assert.equal(oversized.reasoning_effort, "low");
    assert.equal(oversized.reasoning_budget_tokens, 512);
    const profiled = (effort, maxTokens, limit=8192, extra={{}}) => buildQwen4Payload({{
      model: source.model_id, messages:[{{role:"user",content:"x"}}], max_tokens:maxTokens,
      ...(effort === undefined ? {{}} : {{reasoning_effort:effort}}), ...extra,
    }}, source.artifact_path, prompt, limit);
    assert.equal(profiled(undefined, 8192).reasoning_budget_tokens, 512);
    assert.equal(profiled("low", 1536).reasoning_budget_tokens, 512);
    assert.throws(() => profiled("low", 1535), /LEGACY/);
    assert.equal(profiled("medium", 3072).reasoning_budget_tokens, 2048);
    assert.throws(() => profiled("medium", 3071), /STANDARD/);
    assert.equal(profiled("high", 5120).reasoning_budget_tokens, 4096);
    assert.throws(() => profiled("high", 5119), /BALANCED/);
    assert.throws(() => profiled("xhigh", 8192), /GOD MODE.*9216/);
    assert.equal(profiled("xhigh", 16384, 16384).reasoning_budget_tokens, 8192);
    assert.throws(() => profiled("xhigh", 9215, 16384), /GOD MODE/);
    for (const bad of ["minimal", "max", "off", "turbo"]) {{
      assert.throws(() => profiled(bad, 8192), /Unsupported Qwen4 reasoning selection/);
    }}
    const viaOption = buildQwen4Payload({{
      model:source.model_id, messages:[{{role:"user",content:"x"}}], max_tokens:8192,
    }}, source.artifact_path, prompt, 8192, "medium");
    assert.equal(viaOption.reasoning_effort, "medium");
    assert.equal(viaOption.reasoning_budget_tokens, 2048);
    assert.throws(() => buildQwen4Payload({{
      model:source.model_id, messages:[{{role:"user",content:"x"}}], max_tokens:8192,
      reasoning_effort:"high",
    }}, source.artifact_path, prompt, 8192, "low"), /inconsistent/);
    assert.throws(() => profiled("low", 8192, 8192, {{reasoning_budget_tokens:999}}),
      /contradicts/);
    assert.throws(() => buildQwen4Payload(
      {{messages:[{{role:"system",content:{{bad:true}}}}]}}, source.artifact_path, prompt, 8192));
    assert.throws(() => buildQwen4Payload(
      {{messages:[],max_tokens:5}}, source.artifact_path, prompt, 8192));

    const handlers = new Map(), lifecycleCalls = [], outbound = [];
    const templateInputs = [], helperPaths = [];
    const responseCounts = [125000, 120000, 125000];
    let completionNumber = 0;
    let ownership = "STARTED";
    const transitionHash = "a".repeat(64);
    globalThis.fetch = async (input, init={{}}) => {{
      const request = input instanceof Request ? input : new Request(input, init);
      const url = request.url;
      if (url.endsWith("/v1/chat/completions/input_tokens")) {{
        assert.equal(lifecycleCalls.at(-1), "verify-json");
        helperPaths.push(new URL(url).pathname);
        const body = JSON.parse(await request.clone().text());
        templateInputs.push(body);
        assert.equal(body.model, "qwen4");
        assert.equal("cache_prompt" in body, false);
        return new Response(JSON.stringify({{input_tokens:responseCounts.shift()}}));
      }}
      if (url.endsWith("/apply-template")) {{
        assert.equal(lifecycleCalls.at(-1), "verify-json");
        helperPaths.push(new URL(url).pathname);
        const body = JSON.parse(await request.clone().text());
        templateInputs.push(body);
        return new Response(JSON.stringify({{prompt:`render-${{templateInputs.length}}`}}), {{
          headers: {{"content-type":"application/json"}}
        }});
      }}
      if (url.endsWith("/tokenize")) {{
        helperPaths.push(new URL(url).pathname);
        const input = JSON.parse(await request.clone().text());
        assert.equal(input.add_special, true);
        assert.equal(input.parse_special, true);
        const count = responseCounts.shift();
        return new Response(JSON.stringify({{tokens:Array.from({{length:count}}, (_, i) => i)}}), {{
          headers: {{"content-type":"application/json"}}
        }});
      }}
      assert.equal(url, endpoint + "/chat/completions");
      assert.equal(request.method, "POST");
      const body = JSON.parse(await request.clone().text());
      outbound.push(body);
      completionNumber += 1;
      const toolEvent = {{choices:[{{delta:{{tool_calls:[{{index:0,id:"call-1",type:"function",
        function:{{name:"read_fixture",arguments:"{{}}"}}}}]}}}}]}};
      const finalEvent = {{
        choices:[{{delta:{{content:"Policy result: PSI is diagnostic only."}}}}],
      }};
      const event = "data: " + JSON.stringify(completionNumber === 1 ? toolEvent : finalEvent)
        + "\\n\\ndata: [DONE]\\n\\n";
      return new Response(event, {{headers: {{"content-type":"text/event-stream"}}}});
    }};

    const pi = {{
      on: (name, handler) => handlers.set(name, handler),
      registerProvider: (_name, provider) => {{ globalThis.provider = provider; }},
      exec: async (_command, args) => {{
        lifecycleCalls.push(args[0]);
        if (args[0] === "switch-json") return {{
          code:0, stderr:"", stdout:JSON.stringify({{
            api_version:1,operation:"switch",ownership,profile:"QWEN4",pid:321,
            process_start_ticks:456,endpoint,
            safety_policy:"QWEN4-OPERATIONAL-01",policy_transition_sha256:transitionHash,
          }})
        }};
        if (args[0] === "verify-json") return {{
          code:0,stderr:"",stdout:JSON.stringify({{
            api_version:1,operation:"verify",result:"VERIFIED",profile:"QWEN4",pid:321,
            process_start_ticks:456,endpoint,
            safety_policy:"QWEN4-OPERATIONAL-01",policy_transition_sha256:transitionHash,
          }})
        }};
        if (args[0] === "stop-owned-json") return {{
          code:0,stderr:"",stdout:JSON.stringify({{
            api_version:1,operation:"stop_owned",result:"STOPPED",profile:"QWEN4",pid:321,
            process_start_ticks:456,
          }})
        }};
        throw new Error(args[0]);
      }}
    }};
    const stockStreamSimple = async (selected, context, options) => {{
      assert.equal(options.maxRetries, 0);
      assert.equal(options.timeoutMs, 1800000);
      const payload = await options.onPayload(context.raw, selected);
      const response = await options.fetch(endpoint + "/chat/completions", {{
        method:"POST",headers:{{"content-type":"application/json"}},body:JSON.stringify(payload),
      }});
      return response.text();
    }};
    registerLocalModelProjection(pi, stockStreamSimple);

    const defaultModel = {{provider:"deepseek",id:"deepseek-flash"}};
    const defaultCtx = {{cwd:"/tmp",model:defaultModel,hasUI:false}};
    await handlers.get("session_start")({{}}, defaultCtx);
    assert.equal(lifecycleCalls.filter((call) => call === "switch-json").length, 0);

    const qwenCtx = {{cwd:"/tmp",model,hasUI:false}};
    await handlers.get("model_select")({{model}}, qwenCtx);
    assert.equal(lifecycleCalls.filter((call) => call === "switch-json").length, 1);
    const tool = {{
      type:"function",
      function:{{name:"read_fixture",description:"Read the task fixture",
        parameters:{{type:"object",properties:{{}}}}}},
    }};
    const firstRaw = {{
      model:source.model_id,
      messages:[
        {{role:"system",content:"Pi system instructions"}},
        {{role:"user",content:"Inspect task fixture."}},
      ],
      max_tokens:8192,temperature:0.7,seed:9,reasoning_effort:"high",tools:[tool],tool_choice:"auto",
    }};
    const first = await globalThis.provider.streamSimple(
      model, {{raw:firstRaw}}, {{maxRetries:7,maxTokens:8192}});
    assert.match(first, /tool_calls/);
    assert.equal(outbound[0].max_tokens, 6072);
    assert.equal(outbound[0].temperature, 0);
    assert.equal(outbound[0].seed, 1234);
    assert.equal(outbound[0].reasoning_effort, "high");
    assert.equal(outbound[0].reasoning_budget_tokens, 4096);
    assert.equal(outbound[0].tools.length, 1);
    assert.equal(outbound[0].messages[0].content, "Pi system instructions\\n\\n" + prompt);
    assert.equal(templateInputs[0].tools.length, 1);

    const secondRaw = {{
      model:source.model_id,
      messages:[
        {{role:"system",content:"Pi system instructions"}},
        {{role:"user",content:"Inspect task fixture."}},
        {{role:"assistant",content:[{{type:"toolCall",id:"call-1",name:"read_fixture",arguments:{{}}}}]}},
        {{role:"tool",tool_call_id:"call-1",content:"fixture: PSI is diagnostic only."}},
      ],
      max_tokens:8192,tools:[tool],
    }};
    const second = await globalThis.provider.streamSimple(
      model, {{raw:secondRaw}}, {{maxTokens:8192}});
    assert.match(second, /Policy result: PSI is diagnostic only/);
    assert.equal(outbound[1].max_tokens, 8192);
    assert.equal(outbound[1].reasoning_effort, "low");
    assert.equal(outbound[1].reasoning_budget_tokens, 512);
    assert.equal(outbound[1].messages.at(-1).content, "fixture: PSI is diagnostic only.");
    await assert.rejects(() => globalThis.provider.streamSimple(model, {{raw:secondRaw}}, {{
      maxTokens:8192, reasoning:"xhigh",
    }}), /GOD MODE/);
    await assert.rejects(() => globalThis.provider.streamSimple(model, {{raw:secondRaw}}, {{
      maxTokens:8192, reasoning:"max",
    }}), /Unsupported Qwen4 reasoning selection/);
    await assert.rejects(() => globalThis.provider.streamSimple(model, {{raw:secondRaw}}, {{
      maxTokens:8192, reasoning:"medium",
      onPayload: async (payload) => ({{...payload, max_tokens:1}}),
    }}), /requires max_tokens >= 3072/);
    assert.equal(outbound.length, 2);
    await globalThis.provider.streamSimple(model, {{raw:secondRaw}}, {{
      maxTokens:8192, reasoning:"medium",
      onPayload: async (payload) => ({{...payload, max_tokens:8192}}),
    }});
    assert.equal(outbound[2].reasoning_effort, "medium");
    assert.equal(outbound[2].reasoning_budget_tokens, 2048);
    assert.equal(outbound[2].max_tokens, 6072);
    assert.equal(outbound.length, 3);
    assert.deepEqual(helperPaths, gufo
      ? Array(3).fill("/v1/chat/completions/input_tokens")
      : ["/apply-template", "/tokenize", "/apply-template", "/tokenize",
         "/apply-template", "/tokenize"]);
    assert.equal(responseCounts.length, 0);

    const files = readdirSync(evidenceDir).sort();
    const requests = files.filter((name) => name.endsWith(".request.json"));
    const responses = files.filter((name) => name.endsWith(".response.sse"));
    const metadata = files.filter((name) => name.endsWith(".meta.json"));
    assert.equal(requests.length, 3);
    assert.equal(responses.length, 3);
    assert.equal(metadata.length, 3);
    for (let i = 0; i < requests.length; i += 1) {{
      const bytes = readFileSync(`${{evidenceDir}}/${{requests[i]}}`);
      assert.equal(JSON.parse(bytes.toString()).max_tokens, outbound[i].max_tokens);
      assert.equal((statSync(`${{evidenceDir}}/${{requests[i]}}`).mode & 0o777), 0o600);
      assert.match(readFileSync(`${{evidenceDir}}/${{responses[i]}}`, "utf8"), /data:/);
      const meta = JSON.parse(readFileSync(`${{evidenceDir}}/${{metadata[i]}}`, "utf8"));
      assert.equal(meta.prompt_tokens, [125000, 120000, 125000][i]);
      assert.equal(meta.request_sha256, createHash("sha256").update(bytes).digest("hex"));
      assert.equal(meta.response_status, 200);
    }}
    await handlers.get("session_shutdown")({{}}, qwenCtx);
    assert.equal(lifecycleCalls.filter((call) => call === "stop-owned-json").length, 1);

    ownership = "BORROWED";
    await handlers.get("session_start")({{}}, qwenCtx);
    await handlers.get("session_shutdown")({{}}, qwenCtx);
    assert.equal(lifecycleCalls.filter((call) => call === "stop-owned-json").length, 1);

    await handlers.get("session_start")({{}}, defaultCtx);
    assert.equal(lifecycleCalls.filter((call) => call === "switch-json").length, 2);
    console.log("Qwen4 native SSE, actual context fit, tools, evidence, default and ownership "
      + "PASS");
    """
    result = run_node(script, tmp_path, manifest_path)
    assert result.returncode == 0, f"Node harness failed:\n{result.stdout}\n{result.stderr}"


def test_qwen4_user_cancellation_does_not_stop_borrowed_or_owned_runtime(tmp_path: Path) -> None:
    script = f"""
    import assert from "node:assert/strict";
    import {{ readFileSync }} from "node:fs";
    import {{ registerLocalModelProjection, projectLocalModels }}
      from {json.dumps(EXTENSION.as_uri())};
    const manifest = JSON.parse(readFileSync("llm-manifest.json", "utf8"));
    const profile = manifest.runtime_profiles["qwen4-primary"];
    const source = manifest.models[profile.model_ref];
    const endpoint = "http://127.0.0.1:18086/v1";
    const model = {{...projectLocalModels(manifest)[0],provider:"neuralengine-local"}};
    const handlers = new Map(), commands = [];
    globalThis.fetch = async (input, init={{}}) => {{
      const request = input instanceof Request ? input : new Request(input, init);
      if (request.url.endsWith("/v1/chat/completions/input_tokens")) {{
        return new Response(JSON.stringify({{input_tokens:1}}));
      }}
      if (request.url.endsWith("/apply-template")) {{
        return new Response(JSON.stringify({{prompt:"x"}}));
      }}
      if (request.url.endsWith("/tokenize")) return new Response(JSON.stringify({{tokens:[1]}}));
      const signal = init.signal ?? request.signal;
      return new Response(new ReadableStream({{
        start(controller) {{
          signal.addEventListener("abort", () => controller.error(new Error("cancelled")),
            {{once:true}});
        }}
      }}), {{headers:{{"content-type":"text/event-stream"}}}});
    }};
    const transitionHash = "b".repeat(64);
    const pi = {{
      on:(name, handler) => handlers.set(name,handler),
      registerProvider:(_name, provider) => {{ globalThis.provider=provider; }},
      exec:async (_command,args) => {{
        commands.push(args[0]);
        const doc = args[0] === "switch-json"
          ? {{api_version:1,operation:"switch",ownership:"STARTED",profile:"QWEN4",pid:7,
              process_start_ticks:8,endpoint,safety_policy:"QWEN4-OPERATIONAL-01",
              policy_transition_sha256:transitionHash}}
          : {{api_version:1,operation:"verify",result:"VERIFIED",profile:"QWEN4",pid:7,
              process_start_ticks:8,endpoint,safety_policy:"QWEN4-OPERATIONAL-01",
              policy_transition_sha256:transitionHash}};
        return {{code:0,stderr:"",stdout:JSON.stringify(doc)}};
      }}
    }};
    const stock = async (selected, context, options) => {{
      const payload = await options.onPayload(context.raw, selected);
      const response = await options.fetch(endpoint + "/chat/completions", {{
        method:"POST",body:JSON.stringify(payload),signal:context.signal,
      }});
      return response.text();
    }};
    registerLocalModelProjection(pi,stock);
    const ctx = {{cwd:"/tmp",model,hasUI:false}};
    await handlers.get("session_start")({{}},ctx);
    const abort = new AbortController();
    const pending = globalThis.provider.streamSimple(model,{{signal:abort.signal,raw:{{
      model:source.model_id,messages:[{{role:"user",content:"wait"}}],max_tokens:32,
    }},signal:abort.signal}},{{}});
    setTimeout(() => abort.abort(new Error("user cancelled")), 10);
    await assert.rejects(pending);
    assert.equal(commands.filter((command) => command === "stop-owned-json").length, 0);
    console.log("Qwen4 cancellation aborts the request without stopping the runtime PASS");
    """
    result = run_node(script, tmp_path)
    assert result.returncode == 0, f"Node harness failed:\n{result.stdout}\n{result.stderr}"


@pytest.mark.parametrize("manifest_state", ["missing", "unreadable", "invalid"])
def test_invalid_local_manifest_disables_only_local_provider(
    tmp_path: Path,
    manifest_state: str,
) -> None:
    extension = tmp_path / "global-extension" / "local-model-projection.ts"
    extension.parent.mkdir()
    shutil.copy2(EXTENSION, extension)
    manifest = tmp_path / "manifest.json"
    if manifest_state == "unreadable":
        manifest.mkdir()
    elif manifest_state == "invalid":
        manifest.write_text("{}", encoding="utf-8")

    script = f"""
    import assert from "node:assert/strict";
    import {{ registerLocalModelProjection }} from {json.dumps(extension.as_uri())};
    const registrations = [], events = [], warnings = [];
    const builtInRemoteProviders = new Set(["deepseek"]);
    const originalWarn = console.warn;
    console.warn = (...args) => warnings.push(args.join(" "));
    registerLocalModelProjection({{
      registerProvider: (name) => registrations.push(name),
      on: (name) => events.push(name),
    }}, async () => {{ throw new Error("local inference must not run"); }});
    console.warn = originalWarn;
    assert.deepEqual(registrations, []);
    assert.deepEqual(events, []);
    assert.ok(builtInRemoteProviders.has("deepseek"));
    assert.equal(warnings.length, 1);
    assert.match(warnings[0], /NeuralEngine local provider disabled/);
    console.log("invalid local config leaves remote providers available PASS");
    """
    env = os.environ.copy()
    env["NEURALENGINE_MANIFEST"] = str(manifest)
    result = subprocess.run(
        ["node", "--input-type=module", "--experimental-strip-types", "-e", script],
        cwd=Path("/tmp"),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"Node harness failed:\n{result.stdout}\n{result.stderr}"


@pytest.mark.parametrize("working_dir_kind", ["home", "outside"])
def test_global_extension_resolves_manifest_outside_working_directory(
    tmp_path: Path,
    working_dir_kind: str,
) -> None:
    home = tmp_path / "home"
    canonical = home / "Work" / "NeuralEngine"
    canonical.mkdir(parents=True)
    shutil.copy2(ROOT / "llm-manifest.json", canonical / "llm-manifest.json")
    extension = tmp_path / "global-extension" / "local-model-projection.ts"
    extension.parent.mkdir()
    shutil.copy2(EXTENSION, extension)
    outside = tmp_path / "outside"
    outside.mkdir()
    working_dir = home if working_dir_kind == "home" else outside
    script = f"""
    import assert from "node:assert/strict";
    import {{ registerLocalModelProjection }} from {json.dumps(extension.as_uri())};
    let providerName = "";
    const events = [];
    registerLocalModelProjection({{
      registerProvider: (name, provider) => {{
        providerName = name;
        assert.equal(provider.models[0].id, "qwen4-35b-a3b-ud-q4-k-xl");
      }},
      on: (name) => events.push(name),
    }}, async () => {{ throw new Error("local inference must not run"); }});
    assert.equal(providerName, "neuralengine-local");
    assert.deepEqual(events.sort(), ["model_select", "session_shutdown", "session_start"]);
    console.log("canonical manifest resolved outside cwd; no inference started PASS");
    """
    env = os.environ.copy()
    env.pop("NEURALENGINE_MANIFEST", None)
    env["HOME"] = str(home)
    env["NEURALENGINE_QWEN4_SYSTEM_PROMPT"] = str(PROMPT_FIXTURE)
    result = subprocess.run(
        ["node", "--input-type=module", "--experimental-strip-types", "-e", script],
        cwd=working_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"Node harness failed:\n{result.stdout}\n{result.stderr}"
