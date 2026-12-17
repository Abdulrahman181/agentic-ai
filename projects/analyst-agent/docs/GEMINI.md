# Google AI Studio (Gemini API)

AnalystAgent v0.3 talks to Google AI Studio through a native client (`llm/gemini.py`). This page
explains how to set it up, what the client does on the wire, how quotas and costs behave, and how to
prove on your own key that everything works before you deploy.

**Status in one paragraph.** The client was written against Google's documented API and checked
against the wire format that Google's official `google-genai` SDK produces. The service, the agent
loop and every failure path were exercised against a local test double that enforces Google's
documented rules. **The real Google API was never called while this was built** (no key, no network
route to Google). The `preflight` command exists so that your first real call happens in a controlled
way and leaves a report behind.

## Set up

1. Create a key at <https://aistudio.google.com/apikey>.
2. Pick a model id from <https://ai.google.dev/gemini-api/docs/models>. Ids change and old ones are
   retired, so no id is built in: you must set `LLM_MODEL`. Choose a model that lists function
   calling.
3. Put them in `.env` (copy `.env.example`):

```
LLM_PROVIDER=gemini
LLM_MODEL=<the model id you chose>
GEMINI_API_KEY=<your key>
```

4. Run the live check, then use the service:

```powershell
python -m analystagent preflight
python -m analystagent serve
```

If `LLM_PROVIDER` is not set, `gemini` is chosen when `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) is set
and no `GROQ_API_KEY` is. Groq, Ollama and any OpenAI-compatible endpoint still work as optional
secondary providers through the original client.

| Variable | Default | Meaning |
|---|---|---|
| `LLM_PROVIDER` | detected | `gemini` for AI Studio |
| `LLM_MODEL` | none, required | Model id, with or without the `models/` prefix |
| `GEMINI_API_KEY`, `GOOGLE_API_KEY` | none | The key. Sent only in the `x-goog-api-key` header, never in the URL |
| `LLM_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta` | Override for tests or a proxy |
| `LLM_THINKING` | not sent | `minimal`, `low`, `medium`, `high`, `xhigh` (a thinking level) or an integer (a thinking budget). Which one a model accepts depends on the model, see Google's thinking guide |
| `LLM_MAX_TOKENS` | 4096 | Output ceiling per call. Thinking tokens are spent from it, so a low value can end a call with no answer |
| `LLM_TEMPERATURE` | not sent | Sent only when set. Newer Gemini models reject or ignore a custom temperature |
| `LLM_TIMEOUT_S`, `LLM_MAX_RETRIES` | 60, 4 | Per request timeout and retry count |

## Why the native API and not the OpenAI-compatible endpoint

Google also offers an OpenAI-compatible endpoint. This project does not use it for the agent loop
because the documented behaviour of that endpoint breaks multi-step tool calling on the newer
models:

- Newer Gemini models return a `thought_signature` with a function call and require it back on the
  next request. The compatibility layer is documented to lose it in some flows, which fails the second
  step of any tool-using loop with a 400.
- Tool calls can come back without ids, and a result sent back without a function name is rejected
  (`function_response.name` empty).

The native client keeps the original `functionCall` part, including its signature and the server's
call id, in a bounded in-memory store keyed by the id this project generated, and sends it back
unchanged with the tool result. If the part is no longer cached (for example after a restart in the
middle of a run) it sends Google's documented dummy signature on the first function call part only.

## What the client sends

| Our concept | Gemini request |
|---|---|
| System prompt | `systemInstruction` |
| User and assistant turns | `contents` with roles `user` and `model` |
| Tool definitions | `tools[].functionDeclarations`, with the schema reduced to the subset Gemini accepts and types in upper case (`STRING`, `OBJECT`), as the official SDK does |
| Tool choice | `toolConfig.functionCallingConfig.mode = "AUTO"` |
| Tool results | One `user` turn holding one `functionResponse` per call of the previous turn, in call order, with the function name |
| `max_tokens` | `generationConfig.maxOutputTokens` |
| `LLM_THINKING` | `generationConfig.thinkingConfig.thinkingLevel` or `thinkingBudget` |
| Usage | `usageMetadata`: prompt tokens, candidate tokens **plus thinking tokens** as completion tokens |

Responses that cannot be used are classified so the rest of the system reacts correctly:

| Response | Treated as | Effect |
|---|---|---|
| `MALFORMED_FUNCTION_CALL` or unusable arguments | A tool format error | The loop sends the model a correction. Does not count against the circuit breaker |
| Prompt blocked or answer blocked (safety, recitation) | A request-scoped error | Does not count against the breaker |
| Stopped at the token limit with nothing usable | A tool format error whose message names `LLM_MAX_TOKENS` and `LLM_THINKING` | The loop retries within its step limit. Does not count against the breaker. Raise the limit or lower thinking |
| Empty reply with no reason | A provider failure | Counts against the breaker |
| 400 `API key not valid` | Reported as status 401 ("Google rejected the API key"), key never echoed | Counts against the breaker |
| 404 unknown model | Status 404 with a message that points at `LLM_MODEL` | Request-scoped |

## Quotas, rate limits and the daily cap

Google applies quotas **per project**, per model, and they differ by tier and change over time. Read
the current numbers at <https://ai.google.dev/gemini-api/docs/rate-limits>.

- A per-minute 429 is retried. The wait is the `retryDelay` Google returns (or `Retry-After`),
  capped at 30 seconds, with exponential backoff when no hint is given.
- A 429 caused by an exhausted **daily** quota fails at once with `LLMQuotaError` instead of retrying
  for nothing. It still counts against the circuit breaker, so after
  `ANALYST_BREAKER_FAILURES` such failures the service answers `503 llm_unavailable` without calling
  Google, and probes again after the cool-down. Configure `LLM_FALLBACK_MODEL` if you want a second
  model to take over.
- Google resets daily quotas at midnight **Pacific time**. This service's `ANALYST_DAILY_MAX_RUNS`
  and the other daily caps count **UTC** days. The two do not line up, so set your cap
  comfortably below your quota instead of at it.
- Set spending limits in Google Cloud / AI Studio as well. The caps here bound this service's
  traffic and do not help if the key leaks.

## Cost

No prices are built in. Copy the current prices for your exact model id into the pricing file
(`deploy/pricing.example.yaml` is the template, `ANALYST_PRICING_FILE` points at yours). A model that is
not listed is reported with `cost_known: false` and USD caps cannot trigger. On the free tier, write
the prices as `0` explicitly so the runs count as known and free. Thinking tokens are billed as output
tokens by Google, and they are counted as completion tokens here, so the cost estimate includes them.

## Privacy

Everything the model sees leaves your machine: the question, the schema, and the rows of every
result the agent reads. Google's terms differ between the free and the paid tier, and on the free
tier your prompts may be used to improve Google's products. Check the current terms before you point
this at any data you do not own or may not share. For private data use a paid tier or another route,
and consider `ANALYST_STORE_TEXT=0` so that this service does not keep the text either (see
`docs/OPERATIONS.md`).

## Prove it on your key: `preflight`

```powershell
python -m analystagent preflight
python -m analystagent preflight --agent-runs 4 --pricing deploy\pricing.yaml
```

It makes a small number of real calls, prints one line per check and writes
`reports/preflight-<timestamp>.json` (no secrets in it). The exit code is 1 if any check fails.

| Check | What it proves |
|---|---|
| `configuration` | Provider, model, host, key length (never the key) |
| `model metadata` | The model id exists and supports `generateContent`, plus its token limits |
| `plain completion` | A normal reply comes back |
| `usage reported` | Token usage is present, so cost tracking will not show zeros |
| `tool call round trip` | The model calls a tool and uses the result. This is the step that fails when thought signatures are mishandled |
| `bad key classified` | A made-up key is rejected and classified as an authentication failure |
| `agent answer (en)`, `agent answer (ar)` | A real benchmark question answered through the whole agent: grounded, with SQL |
| `agent decline (en)` | A question the data cannot answer is declined without SQL |

Agent runs spend real tokens (a few thousand per run). Use `--agent-runs 0` to skip them. A passing
preflight is evidence that the integration works with that model on that day. It is not an accuracy
measurement. For accuracy run `python -m analystagent eval` and read `docs/EVALUATION.md`.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `API key not valid` (400) | Wrong or revoked key, or a key from another project | Create a new key, check `GEMINI_API_KEY` |
| `model '...' was not found` (404) | Retired or misspelled `LLM_MODEL` | Pick a current id from the models page, run `preflight` |
| `LLMQuotaError` | Daily quota used up | Wait for the Pacific-time reset, raise the quota or use a paid tier, set a lower `ANALYST_DAILY_MAX_RUNS` |
| Many slow calls, retries in the log | Per-minute quota | Lower `ANALYST_MAX_CONCURRENCY` and the rate limit, or raise the quota |
| `thought_signature` error | Part cache miss plus a model that validates strictly | Report it with the model id. The retry path already sends the documented dummy value |
| "no usable answer, stopped at the token limit" | `LLM_MAX_TOKENS` too low for the thinking the model does | Raise `LLM_MAX_TOKENS` or lower `LLM_THINKING` |
| Answers are declined that should work | Model too weak at tool calling | Try a larger model and compare with `eval` |

## What was verified, and what was not

| Claim | Evidence |
|---|---|
| The request body matches what Google's official SDK sends | `tests/test_llm_gemini.py::test_the_request_matches_the_wire_format_the_official_sdk_sends` compares against a request captured from the SDK (`tests/fixtures/gemini/sdk_request.json`) |
| Thought signatures round-trip, and the dummy value is used on a cache miss | `test_the_thought_signature_is_echoed_back_on_the_next_request`, `test_an_unknown_call_id_gets_the_documented_dummy_signature_on_the_first_call_only` |
| Thinking tokens are counted | `test_thinking_tokens_count_as_completion_tokens` |
| Rate limits wait as told, daily quota fails fast | `test_a_rate_limit_waits_for_the_delay_google_asks_for`, `test_an_exhausted_daily_quota_fails_fast_without_retrying` |
| The agent answers every answerable benchmark question through this client against a strict test double | `tests/test_gemini_stub.py::test_every_answerable_benchmark_question_works_through_the_gemini_path` |
| The preflight command passes and fails correctly | `tests/test_preflight.py` |
| **The real Google API accepts these requests and the real models behave** | **Not verified.** Run `preflight` |
| **Accuracy of any Gemini model on the benchmark** | **Not measured.** Run `eval` |

The test double encodes Google's *documented* rules (signature rule, response counts, field names,
quota errors). It is not Google's server, and where the documentation is incomplete or wrong the
test double shares the gap.
