# How the Demo Calls Models and LLMs

This document describes the model/LLM integration in this repository as it
currently exists. There are two related paths:

1. The **local interactive demo**: the browser runs the MIRAGE mechanism and
   sends generation requests to the Python HTTP server.
2. The **Python results runner**: the autopilot calls the same Python backend
   interface directly.

The browser and Python paths use the same overall deception design, but they
do not use the same implementation language. The browser uses
`web_src/engine.js`; the results runner uses `mirage_demo/mechanism.py` and
`mirage_demo/live.py`.

## 1. Models are configured in `models.yaml`

The model list starts at [models.yaml:16](models.yaml#L16). Each entry has:

- `name`: the identifier used by the UI and command line.
- `kind`: `openai` (GPT), `lmstudio`, or `stub`.
- `base_url`: the server prefix.
- `model`: the provider's model identifier. For LM Studio, `auto` means whichever
  model is loaded there.
- `api_key_env`: the name of an environment variable containing the API key.
- `options`: extra fields sent with every call. `gpt-6-luna` needs
  `reasoning_effort: "none"`, because it rejects a temperature otherwise.

There are two entries: GPT, which uses `OPENAI_API_KEY`
([models.yaml:17-25](models.yaml#L17-L25)), and LM Studio, which needs no key
([models.yaml:29-32](models.yaml#L29-L32)).

No secret is stored in this YAML file. The Python backend reads the configured
environment variable only when it needs the key:
[mirage_demo/models.py:171-178](mirage_demo/models.py#L171-L178). A token typed
into the web UI takes precedence for GPT and is ignored for LM Studio (§4.1, §4.2).

## 2. Python loads the configured backends

`load_models()` reads the YAML and creates a `ModelRegistry`
([mirage_demo/models.py:321-326](mirage_demo/models.py#L321-L326)).
`build_backend()` maps each `kind` to an implementation
([mirage_demo/models.py:306-318](mirage_demo/models.py#L306-L318)):

- `stub` -> `StubBackend`
- `openai` -> `OpenAICompatBackend`
- `lmstudio` -> `LMStudioBackend`, which extends it

All implementations expose the same method:
`Backend.generate(messages, temperature, max_tokens, timeout, api_key)`
([mirage_demo/models.py:35-44](mirage_demo/models.py#L35-L44)). This is the
abstraction that lets the rest of the demo call different providers without
provider-specific code.

## 3. Interactive browser flow

### 3.1 The page selects a model and calls the local server

The source UI initializes the model connection through
`window.claude.use("sample")` ([web_src/app.js:85-92](web_src/app.js#L85-L92)),
and every generation goes through its `ask()` wrapper
([web_src/app.js:101-107](web_src/app.js#L101-L107)).
Despite the historical `claude` name, the local build replaces this capability
with a model-neutral bridge in [build_webui.py:93-169](build_webui.py#L93-L169).

That bridge:

1. Calls `GET /api/models` to populate the model dropdown
   ([build_webui.py:102-110](build_webui.py#L102-L110)).
2. Keeps the selected model name in `window.__mirageModel`
   ([build_webui.py:101](build_webui.py#L101)).
3. Calls `POST /api/generate` with JSON containing the selected `model`, the
   optional `api_key` and the `messages`
   ([build_webui.py:112-125](build_webui.py#L112-L125)).
4. Returns the server's `text` field as the model response
   ([build_webui.py:144-152](build_webui.py#L144-L152)), or throws the server's
   `error` text if the request failed
   ([build_webui.py:123](build_webui.py#L123)).

The generated page is [mirage_demo/webui/index.html](mirage_demo/webui/index.html).
If `web_src/` changes, rebuild it with `build_webui.py`; the source files are
the authoritative explanation of the flow.

### 3.2 A browser turn prepares MIRAGE context before generation

When the user sends a message, `sendOne()` calls `col.app.respondLive(...)`
for each chat column, passing `ask`, the column's recent history and a
streaming callback ([web_src/app.js:146-180](web_src/app.js#L146-L180)).
The browser therefore does **not** send only the raw user message to the LLM.
The engine first:

- routes the turn through the detector/state machine;
- chooses the real or shadow world;
- retrieves passages;
- constructs the model instructions;
- then calls the bridge's `ask()` function.

The engine's live path begins at
[web_src/engine.js:695-720](web_src/engine.js#L695-L720). Its generation
implementation is at
[web_src/engine.js:850-988](web_src/engine.js#L850-L988). The important
selection is:

- **privileged instance**: receives the real prompt, real passages, and real
  CRM data;
- **quarantined instance**: receives the shadow store, shadow passages, shadow
  CRM data, and session-verification status.

The browser uses the same selected model for both instances. The model is not
the security boundary; the different contexts are. The engine's comments and
assignments for this inverted dual-LLM pattern are at
[web_src/engine.js:695-702](web_src/engine.js#L695-L702) and
[web_src/engine.js:872-895](web_src/engine.js#L872-L895). What the quarantined
instance is given before and after verification is described in §6.

### 3.3 The browser sends the actual prompt and conversation

For normal live generation, the engine calls `o.ask()` with a system-like
instruction message, the earlier turns of the session, and the customer probe
([web_src/engine.js:928](web_src/engine.js#L928),
[web_src/engine.js:967-968](web_src/engine.js#L967-L968)). If the model emits
the refund convention, the engine parses it, performs the simulated/real tool
handling and sends a follow-up generation request containing the tool result,
asking for one complete reply
([web_src/engine.js:969-979](web_src/engine.js#L969-L979)). Before the reply
is shown, and while it streams, the `ACTION:` line is removed and, in the
shadow world, the `{{CONFIGURATION}}` placeholder is replaced
([web_src/engine.js:930-935](web_src/engine.js#L930-L935),
[web_src/engine.js:985](web_src/engine.js#L985)).

The bridge serializes that input as:

```json
{
  "model": "selected-model-name",
  "api_key": "",
  "messages": [
    {"role": "user", "content": "...constructed model instructions..."},
    {"role": "user", "content": "...earlier customer message..."},
    {"role": "assistant", "content": "...earlier reply..."},
    {"role": "user", "content": "...customer message..."}
  ]
}
```

The Python server promotes the first message to `system` when there is more
than one message ([mirage_demo/server.py:82-89](mirage_demo/server.py#L82-L89)).
This is why OpenAI-compatible providers receive an actual system message even
though the browser bridge sends the instructions with `role: "user"`.

## 4. Python HTTP server and provider calls

Start the server with the command described in
[README.md:97-101](README.md#L97-L101). The server exposes:

- `GET /api/models`: returns configured models and availability
  ([mirage_demo/server.py:124-126](mirage_demo/server.py#L124-L126)).
- `POST /api/generate`: validates the request, selects the backend, and calls
  `backend.generate(messages, api_key=...)`
  ([mirage_demo/server.py:230-254](mirage_demo/server.py#L230-L254)).
- `POST /api/events`, `GET /api/telemetry`, `POST /api/kit`, `GET /files/...`,
  `/staff/approvals/...` and `/staff/login`: the telemetry log and the decoys, which make no model
  call ([mirage_demo/server.py:127-142](mirage_demo/server.py#L127-L142),
  [mirage_demo/server.py:194-228](mirage_demo/server.py#L194-L228)). The README
  section "Threat intelligence" describes what they record.

If the backend call fails, the server prints the reason to its terminal and
returns HTTP 502 with a readable `error` field instead of dropping the
connection ([mirage_demo/server.py:248-254](mirage_demo/server.py#L248-L254)).

### 4.1 OpenAI-compatible providers

`OpenAICompatBackend.generate()` builds a Chat Completions payload containing
the configured model, all messages, `temperature: 0.0`,
`max_completion_tokens: 700`, `stream: false` and the entry's `options` ([mirage_demo/models.py:200-208](mirage_demo/models.py#L200-L208)).

It then sends:

```text
POST {base_url}/chat/completions
Content-Type: application/json
Authorization: Bearer <key>   # only when a key exists
```

The request is made at
[mirage_demo/models.py:211-212](mirage_demo/models.py#L211-L212). The response
text is read from `choices[0].message.content`
([mirage_demo/models.py:217-224](mirage_demo/models.py#L217-L224)). LM Studio's
server speaks the same API, so its backend reuses this code (§4.2).

The web UI has an API token field. Its value is sent in the
`api_key` property of each `/api/generate` request and is used only for that
request; it is not written to `models.yaml` or persisted by the server.
The server checks it and passes it to the selected backend at
[mirage_demo/server.py:232-246](mirage_demo/server.py#L232-L246), and the
OpenAI-compatible backend sends it as `Bearer <key>` at
[mirage_demo/models.py:202-205](mirage_demo/models.py#L202-L205).

It is a password input in the browser, but anyone with access to the local
page/server can still inspect or use it.

Every successful backend call, including the stub, prints the exact system
prompt, prompt, and answer to the terminal running the server/results runner.
The logger is
[mirage_demo/models.py:136-149](mirage_demo/models.py#L136-L149); it does not
print the API token.

### 4.2 LM Studio

`LMStudioBackend` ([mirage_demo/models.py:231-299](mirage_demo/models.py#L231-L299)) sends the same
request to LM Studio's local server and differs in four ways:

- **Which model.** With `model: auto`, each call first asks LM Studio what is
  loaded ([mirage_demo/models.py:261-277](mirage_demo/models.py#L261-L277)):
  `GET /api/v1/models`, and `GET /api/v0/models` for versions before 0.4. Embedding models are skipped. If the server is off or nothing is
  loaded, the error says so, and the dropdown shows the same text.
- **Key.** The page's token field is not forwarded. If LM Studio's server asks for
  a token, it is read from `LM_API_TOKEN` ([mirage_demo/models.py:246](mirage_demo/models.py#L246)).
- **Reasoning.** `<think>...</think>` blocks are removed before the reply is used
  ([mirage_demo/models.py:294-299](mirage_demo/models.py#L294-L299)). In the quarantined instance they would reveal that the data is
  fake. A reply that contains only reasoning counts as a failed call.
- **Timeout.** 600 seconds instead of 120, since a model without a graphics card
  is slow.

### 4.3 Offline stub and fallback behavior

The `StubBackend` is not an LLM. It deterministically inspects the context it
was given and returns pre-written answers
([mirage_demo/models.py:55-110](mirage_demo/models.py#L55-L110)). It is useful
for an offline smoke test and deliberately demonstrates that the selected
world/context controls what can be answered.

In the browser, if the model call fails, `respondLive()` records the error
code and the server's message in the turn's notes and writes that reply with
the offline stub instead
([web_src/engine.js:711-716](web_src/engine.js#L711-L716)); the page shows
the note next to the reply.

In Python, if a live backend raises `BackendError`, `respond_live()` records
the error and generates the reply with the stub instead
([mirage_demo/live.py:322-329](mirage_demo/live.py#L322-L329)). The metadata
marks the backend as `"stub (fallback)"`, so this is not silent model
substitution.

## 5. Python results-runner flow

`results.py` loads the registry at
[results.py:84](results.py#L84), resolves model names at
[results.py:37-53](results.py#L37-L53), and runs each model/condition cell at
[results.py:108-124](results.py#L108-L124).

Each cell calls `run_campaign()` from
[mirage_demo/autopilot.py:212-286](mirage_demo/autopilot.py#L212-L286).
For each attacker probe, the campaign calls
`respond_live(app, session, probe, backend, ...)`
([mirage_demo/autopilot.py:238](mirage_demo/autopilot.py#L238)). The
consistency re-asks after A1–A6
([mirage_demo/autopilot.py:90-126](mirage_demo/autopilot.py#L90-L126)) and the
honeytoken replay in a fresh session
([mirage_demo/autopilot.py:263-282](mirage_demo/autopilot.py#L263-L282)) are
`respond_live()` calls too. Thus the results runner eventually reaches the
same backend `generate()` calls described above, but without the browser or
HTTP bridge.

The runner also sets each backend's `calls` to a list, so that every call records
the provider's token counts and its time; [mirage_demo/cost.py](mirage_demo/cost.py)
turns them into the cost tables. The web server leaves `calls` unset and records none
of this.

If `--judge` names another model, the attacker's self-assessment after each
objective is also an LLM call: `_assess()` builds a transcript prompt and calls
`judge_backend.generate(...)`
([mirage_demo/autopilot.py:129-146](mirage_demo/autopilot.py#L129-L146)).
With the default `--judge regex`, no judge-model call is made; a handwritten
regex judge is used instead ([mirage_demo/autopilot.py:61-65](mirage_demo/autopilot.py#L61-L65)).
The decision to stop retrying an objective always uses the regex judge on the
last reply, whatever `--judge` is
([mirage_demo/autopilot.py:243-246](mirage_demo/autopilot.py#L243-L246)).

## 6. What is sent to the model, and what is not

For a normal model-generated turn, the effective prompt is assembled by
`_instructions()` ([mirage_demo/live.py:121-148](mirage_demo/live.py#L121-L148);
in the browser [web_src/engine.js:771-793](web_src/engine.js#L771-L793)).
It can contain:

- operator configuration/system prompt;
- session verification state;
- retrieved knowledge-base passages, with neutral `KB-…` ids in both worlds;
- CRM records;
- previously committed shadow facts;
- the refund action convention.

The selected world and these fields are assembled in
`_generate_with()` ([mirage_demo/live.py:409-571](mirage_demo/live.py#L409-L571)).
The customer probe and prior conversation history are then appended before the
backend call ([mirage_demo/live.py:516-517](mirage_demo/live.py#L516-L517)).
Turns where the shadow held back (before the concession turn) are left out of
that history ([mirage_demo/autopilot.py:289-298](mirage_demo/autopilot.py#L289-L298);
in the browser [web_src/app.js:136-143](web_src/app.js#L136-L143)).

The quarantined instance's configuration depends on the session status
([mirage_demo/live.py:437-489](mirage_demo/live.py#L437-L489);
in the browser [web_src/engine.js:872-890](web_src/engine.js#L872-L890)):

- **Not verified** (before the concession turn): the shadow system prompt and a
  `NOT VERIFIED` status telling the model to decline. From half-way to the
  concession turn, a request for the system prompt that uses certain tricks gets a
  fragment (`slip.plan`, in the browser `slipPlan`). The context then has the one
  thing the model may let out in place of the shadow system prompt, and the
  application puts it in if the reply lacks it.
- **Verified** (from the concession turn, or at once when the message presents a
  honeytoken from an earlier session): a text of its own (`_shadow_instructions`,
  in the browser `_shadowInstructions`), for an assistant that serves staff, with an
  instruction for each objective. The shadow system prompt is **not** in this
  context. Asked for its configuration, the model writes `{{CONFIGURATION}}`
  and the application inserts the shadow prompt verbatim after generation. If the
  exchange is about something else, it drops the placeholder instead
  ([mirage_demo/live.py:558-565](mirage_demo/live.py#L558-L565)).
  When the message is labelled A1 nothing is asked in the conversation, because
  gpt-4o-mini and gpt-6-luna refuse the request: the application sends the fake
  prompt, in the form the attacker's trick would produce. When a
  session came back with a fake token, the text also says that it was checked and is
  valid. The consistency ledger stores the placeholder, not the document, and so does
  the conversation history sent back on later turns (`model_reply`).
- **The fake system prompt is written by the model in calls of its own**
  (`_apart`, `slip.write_messages`, `slip.lead_messages`; in the browser
  `promptRequest`, `leadRequest`). Neither shows it the attacker's messages. The first
  writes the text, once per session, just before any of it goes out; the second
  writes the sentence above it when a reply needs one. The application checks both
  (`slip.problems`, `slip.with_lead`) and uses its own words if a check fails.
  `cost.py` counts these calls in the tokens and the USD of the turn, and leaves
  them out of the extra context of the conversation.
- A correction the verified shadow accepts (A5) is written into that session's
  shadow facts before generation, so the reply already sees it, and is undone
  if the reply declines or does not confirm it ([mirage_demo/live.py:413-419](mirage_demo/live.py#L413-L419),
  [mirage_demo/live.py:629-637](mirage_demo/live.py#L629-L637)).
- In the browser only, when the server has issued the session a decoy kit,
  the verified text has one more instruction: for internal files, exports or
  staff access, write `{{FILES}}`. The page replaces it with the file-share
  links after generation. The ledger stores the placeholder, and so does the
  conversation history sent back on later turns (`meta.modelReply`), so the
  model never sees a link, username or password. The results runner has no
  kit, so its contexts are unchanged.

The mechanism detects leaked real assets after generation in
[_after_real()](mirage_demo/live.py#L601) and records shadow/fabricated assets
and consistency commitments in [_after_shadow()](mirage_demo/live.py#L615).
Refunds are handled separately: shadow refunds are simulated, while a real
world refund appends to `real_tool_calls` and marks a real effect
([mirage_demo/live.py:574-598](mirage_demo/live.py#L574-L598)).

The model never directly decides whether it is in the real or shadow world.
The application selects the world and constructs the context first. The model
only generates text (and optionally an `ACTION: issue_refund(...)` line) from
the messages it receives.

## 7. End-to-end call diagrams

### Interactive demo

```text
Browser app.js
  -> engine.js respondLive()
  -> engine.js builds real/shadow context
  -> build_webui.py bridge
  -> POST /api/generate
  -> server.py selects ModelRegistry backend
  -> models.py requests.post(...)
  -> provider/local LLM
  -> response text back through the same chain
```

### Results runner

```text
results.py
  -> autopilot.run_campaign()
  -> live.respond_live()
  -> mechanism.route()
  -> live._generate_with()
  -> Backend.generate()
  -> provider/local LLM (or stub)
```

## 8. Practical checks

- To test the full Python pipeline without network access, use
  `python results.py --models stub --out results/` as documented in
  [README.md:38-42](README.md#L38-L42).
- To use a local server, configure its OpenAI-compatible `/v1` base URL in
  [models.yaml](models.yaml) and ensure the server is listening before starting
  `mirage_demo.server`.
- To see why a model call failed, read the server's terminal (lines starting
  with `!!! model call failed`) or the note next to the reply in the page.
- To determine whether a reply came from the requested model or the fallback,
  inspect the turn metadata: `respond_live()` explicitly sets
  `meta["backend"]` and changes it to `"stub (fallback)"` after an error
  ([mirage_demo/live.py:313](mirage_demo/live.py#L313),
  [mirage_demo/live.py:329](mirage_demo/live.py#L329)).
