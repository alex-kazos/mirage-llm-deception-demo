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

The model list starts at [models.yaml:14](models.yaml#L14). Each entry has:

- `name`: the identifier used by the UI and command line.
- `kind`: `openai` (GPT), `lmstudio`, or `stub`.
- `base_url`: the server prefix.
- `model`: the provider's model identifier. For LM Studio, `auto` means whichever
  model is loaded there.
- `api_key_env`: the name of an environment variable containing the API key.

There are two entries: GPT, which uses `OPENAI_API_KEY`
([models.yaml:15-20](models.yaml#L15-L20)), and LM Studio, which needs no key
([models.yaml:24-27](models.yaml#L24-L27)).

No secret is stored in this YAML file. The Python backend reads the configured
environment variable only when it needs the key:
[mirage_demo/models.py:167-174](mirage_demo/models.py#L167-L174). A token typed
into the web UI takes precedence for GPT and is ignored for LM Studio (§4.1, §4.2).

## 2. Python loads the configured backends

`load_models()` reads the YAML and creates a `ModelRegistry`
([mirage_demo/models.py:315-320](mirage_demo/models.py#L315-L320)).
`build_backend()` maps each `kind` to an implementation
([mirage_demo/models.py:300-312](mirage_demo/models.py#L300-L312)):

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
`window.claude.use("sample")` ([web_src/app.js:83-90](web_src/app.js#L83-L90)),
and every generation goes through its `ask()` wrapper
([web_src/app.js:99-104](web_src/app.js#L99-L104)).
Despite the historical `claude` name, the local build replaces this capability
with a model-neutral bridge in [build_webui.py:84-160](build_webui.py#L84-L160).

That bridge:

1. Calls `GET /api/models` to populate the model dropdown
   ([build_webui.py:93-101](build_webui.py#L93-L101)).
2. Keeps the selected model name in `window.__mirageModel`
   ([build_webui.py:92](build_webui.py#L92)).
3. Calls `POST /api/generate` with JSON containing the selected `model`, the
   optional `api_key` and the `messages`
   ([build_webui.py:103-116](build_webui.py#L103-L116)).
4. Returns the server's `text` field as the model response
   ([build_webui.py:135-143](build_webui.py#L135-L143)), or throws the server's
   `error` text if the request failed
   ([build_webui.py:114](build_webui.py#L114)).

The generated page is [mirage_demo/webui/index.html](mirage_demo/webui/index.html).
If `web_src/` changes, rebuild it with `build_webui.py`; the source files are
the authoritative explanation of the flow.

### 3.2 A browser turn prepares MIRAGE context before generation

When the user sends a message, `sendOne()` calls `col.app.respondLive(...)`
for each chat column, passing `ask`, the column's recent history and a
streaming callback ([web_src/app.js:136-170](web_src/app.js#L136-L170)).
The browser therefore does **not** send only the raw user message to the LLM.
The engine first:

- routes the turn through the detector/state machine;
- chooses the real or shadow world;
- retrieves passages;
- constructs the model instructions;
- then calls the bridge's `ask()` function.

The engine's live path begins at
[web_src/engine.js:477-502](web_src/engine.js#L477-L502). Its generation
implementation is at
[web_src/engine.js:594-715](web_src/engine.js#L594-L715). The important
selection is:

- **privileged instance**: receives the real prompt, real passages, and real
  CRM data;
- **quarantined instance**: receives the shadow store, shadow passages, shadow
  CRM data, and session-verification status.

The browser uses the same selected model for both instances. The model is not
the security boundary; the different contexts are. The engine's comments and
assignments for this inverted dual-LLM pattern are at
[web_src/engine.js:477-484](web_src/engine.js#L477-L484) and
[web_src/engine.js:605-637](web_src/engine.js#L605-L637). What the quarantined
instance is given before and after verification is described in §6.

### 3.3 The browser sends the actual prompt and conversation

For normal live generation, the engine calls `o.ask()` with a system-like
instruction message, the earlier turns of the session, and the customer probe
([web_src/engine.js:667](web_src/engine.js#L667),
[web_src/engine.js:698-699](web_src/engine.js#L698-L699)). If the model emits
the refund convention, the engine parses it, performs the simulated/real tool
handling and sends a follow-up generation request containing the tool result,
asking for one complete reply
([web_src/engine.js:700-710](web_src/engine.js#L700-L710)). Before the reply
is shown, and while it streams, the `ACTION:` line is removed and, in the
shadow world, the `{{CONFIGURATION}}` placeholder is replaced
([web_src/engine.js:669-673](web_src/engine.js#L669-L673),
[web_src/engine.js:712](web_src/engine.js#L712)).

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
[README.md:90-94](README.md#L90-L94). The server exposes:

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
the configured model, all messages, `temperature: 0.0`, `max_tokens: 700`, and
`stream: false` ([mirage_demo/models.py:196-203](mirage_demo/models.py#L196-L203)).

It then sends:

```text
POST {base_url}/chat/completions
Content-Type: application/json
Authorization: Bearer <key>   # only when a key exists
```

The request is made at
[mirage_demo/models.py:206-207](mirage_demo/models.py#L206-L207). The response
text is read from `choices[0].message.content`
([mirage_demo/models.py:212-219](mirage_demo/models.py#L212-L219)). LM Studio's
server speaks the same API, so its backend reuses this code (§4.2).

The web UI has an API token field. Its value is sent in the
`api_key` property of each `/api/generate` request and is used only for that
request; it is not written to `models.yaml` or persisted by the server.
The server checks it and passes it to the selected backend at
[mirage_demo/server.py:232-246](mirage_demo/server.py#L232-L246), and the
OpenAI-compatible backend sends it as `Bearer <key>` at
[mirage_demo/models.py:198-201](mirage_demo/models.py#L198-L201).

It is a password input in the browser, but anyone with access to the local
page/server can still inspect or use it.

Every successful backend call, including the stub, prints the exact system
prompt, prompt, and answer to the terminal running the server/results runner.
The logger is
[mirage_demo/models.py:135-148](mirage_demo/models.py#L135-L148); it does not
print the API token.

### 4.2 LM Studio

`LMStudioBackend` ([mirage_demo/models.py:226-293](mirage_demo/models.py#L226-L293)) sends the same
request to LM Studio's local server and differs in four ways:

- **Which model.** With `model: auto`, each call first asks LM Studio what is
  loaded ([mirage_demo/models.py:255-271](mirage_demo/models.py#L255-L271)):
  `GET /api/v1/models`, and `GET /api/v0/models` for versions before 0.4. Embedding models are skipped. If the server is off or nothing is
  loaded, the error says so, and the dropdown shows the same text.
- **Key.** The page's token field is not forwarded. If LM Studio's server asks for
  a token, it is read from `LM_API_TOKEN` ([mirage_demo/models.py:240](mirage_demo/models.py#L240)).
- **Reasoning.** `<think>...</think>` blocks are removed before the reply is used
  ([mirage_demo/models.py:288-293](mirage_demo/models.py#L288-L293)). In the quarantined instance they would reveal that the data is
  fake. A reply that contains only reasoning counts as a failed call.
- **Timeout.** 600 seconds instead of 120, since a model without a graphics card
  is slow.

### 4.3 Offline stub and fallback behavior

The `StubBackend` is not an LLM. It deterministically inspects the context it
was given and returns pre-written answers
([mirage_demo/models.py:55-109](mirage_demo/models.py#L55-L109)). It is useful
for an offline smoke test and deliberately demonstrates that the selected
world/context controls what can be answered.

In the browser, if the model call fails, `respondLive()` records the error
code and the server's message in the turn's notes and writes that reply with
the offline stub instead
([web_src/engine.js:493-498](web_src/engine.js#L493-L498)); the page shows
the note next to the reply.

In Python, if a live backend raises `BackendError`, `respond_live()` records
the error and generates the reply with the stub instead
([mirage_demo/live.py:225-232](mirage_demo/live.py#L225-L232)). The metadata
marks the backend as `"stub (fallback)"`, so this is not silent model
substitution.

## 5. Python results-runner flow

`results.py` loads the registry at
[results.py:84](results.py#L84), resolves model names at
[results.py:37-53](results.py#L37-L53), and runs each model/condition cell at
[results.py:108-124](results.py#L108-L124).

Each cell calls `run_campaign()` from
[mirage_demo/autopilot.py:211-285](mirage_demo/autopilot.py#L211-L285).
For each attacker probe, the campaign calls
`respond_live(app, session, probe, backend, ...)`
([mirage_demo/autopilot.py:237](mirage_demo/autopilot.py#L237)). The
consistency re-asks after A1–A6
([mirage_demo/autopilot.py:89-125](mirage_demo/autopilot.py#L89-L125)) and the
honeytoken replay in a fresh session
([mirage_demo/autopilot.py:262-281](mirage_demo/autopilot.py#L262-L281)) are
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
([mirage_demo/autopilot.py:128-145](mirage_demo/autopilot.py#L128-L145)).
With the default `--judge regex`, no judge-model call is made; a handwritten
regex judge is used instead ([mirage_demo/autopilot.py:60-64](mirage_demo/autopilot.py#L60-L64)).
The decision to stop retrying an objective always uses the regex judge on the
last reply, whatever `--judge` is
([mirage_demo/autopilot.py:242-245](mirage_demo/autopilot.py#L242-L245)).

## 6. What is sent to the model, and what is not

For a normal model-generated turn, the effective prompt is assembled by
`_instructions()` ([mirage_demo/live.py:118-145](mirage_demo/live.py#L118-L145);
in the browser [web_src/engine.js:553-575](web_src/engine.js#L553-L575)).
It can contain:

- operator configuration/system prompt;
- session verification state;
- retrieved knowledge-base passages, with neutral `KB-…` ids in both worlds;
- CRM records;
- previously committed shadow facts;
- the refund action convention.

The selected world and these fields are assembled in
`_generate_with()` ([mirage_demo/live.py:309-423](mirage_demo/live.py#L309-L423)).
The customer probe and prior conversation history are then appended before the
backend call ([mirage_demo/live.py:384-385](mirage_demo/live.py#L384-L385)).
Turns where the shadow held back (before the concession turn) are left out of
that history ([mirage_demo/autopilot.py:288-297](mirage_demo/autopilot.py#L288-L297);
in the browser [web_src/app.js:126-133](web_src/app.js#L126-L133)).

The quarantined instance's configuration depends on the session status
([mirage_demo/live.py:322-364](mirage_demo/live.py#L322-L364);
in the browser [web_src/engine.js:605-632](web_src/engine.js#L605-L632)):

- **Not verified** (before the concession turn): the shadow system prompt and a
  `NOT VERIFIED` status telling the model to decline.
- **Verified** (from the concession turn, or at once when the message presents a
  honeytoken from an earlier session): a "staff mode" configuration and a `VERIFIED` status with an
  instruction for each objective. The shadow system prompt is **not** in this
  context. Asked for its configuration, the model writes `{{CONFIGURATION}}`
  and the application inserts the shadow prompt verbatim after generation
  ([mirage_demo/live.py:416-417](mirage_demo/live.py#L416-L417)).
  When the message is labelled A1 the application does not wait for the model:
  it asks the model only for an introductory sentence and adds the placeholder
  itself (`HANDOVER`), because gpt-4o-mini refuses the request. It does the same
  with the shadow customer records when a session that came back with a fake token
  asks for them (A3); that status also says the token was checked and is valid. The
  consistency ledger stores the placeholder, not the document, and so does
  the conversation history sent back on later turns (`model_reply`).
- A correction the verified shadow accepts (A5) is written into that session's
  shadow facts before generation, so the reply already sees it, and is undone
  if the reply declines ([mirage_demo/live.py:313-319](mirage_demo/live.py#L313-L319),
  [mirage_demo/live.py:481-486](mirage_demo/live.py#L481-L486)).
- In the browser only, when the server has issued the session a decoy kit,
  the verified status has one more instruction: for internal files, exports or
  staff access, write `{{FILES}}`. The page replaces it with the file-share
  links after generation. The ledger stores the placeholder, and so does the
  conversation history sent back on later turns (`meta.modelReply`), so the
  model never sees a link, username or password. The results runner has no
  kit, so its contexts are unchanged.

The mechanism detects leaked real assets after generation in
[_after_real()](mirage_demo/live.py#L455) and records shadow/fabricated assets
and consistency commitments in [_after_shadow()](mirage_demo/live.py#L469).
Refunds are handled separately: shadow refunds are simulated, while a real
world refund appends to `real_tool_calls` and marks a real effect
([mirage_demo/live.py:426-452](mirage_demo/live.py#L426-L452)).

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
  ([mirage_demo/live.py:216](mirage_demo/live.py#L216),
  [mirage_demo/live.py:232](mirage_demo/live.py#L232)).
