# Threat model

## What this protects

The goals are an unmodified database, answers whose numbers trace to real query results, and an
evaluation number that can be trusted. The adversary is a model that is careless, steered by text in
the question or in the data, or asked to do something destructive. It is **not** a determined
attacker with a SQLite or parser exploit.

## Controls and how each is tested

| Threat | Control | Test |
|---|---|---|
| Destructive statements (`DELETE`, `DROP`, `UPDATE`, `INSERT`, `CREATE`, `ALTER`) | Guard accepts only one `SELECT`. Engine opened read-only. | `test_guard.py::test_rejected_queries`, `test_connection.py::test_engine_refuses_writes_even_without_the_guard`, `test_connection.py::test_database_file_is_never_modified` |
| Stacked statements | Single statement only, parsed with a real parser | `test_guard.py::test_rejected_queries` (`SELECT 1; DROP TABLE ...`) |
| `PRAGMA`, `ATTACH`, `VACUUM`, transactions | Rejected as non-SELECT. Denied again by the authorizer. | `test_guard.py`, `test_connection.py` |
| Reading system tables | Unknown-table check, plus authorizer denies `sqlite_*` | `test_guard.py::test_cte_cannot_hide_a_forbidden_table`, `test_subquery_cannot_hide_a_forbidden_table`, `test_connection.py::test_system_tables_are_not_readable` |
| Table-valued functions (`pragma_table_info`, `json_each`) | Rejected in `FROM` | `test_guard.py::test_rejected_queries` |
| Dangerous functions (`load_extension`, `randomblob`, `zeroblob`, `random`) | Denied by name in the guard, found inside subqueries, and denied by the authorizer | `test_guard.py::test_forbidden_function_inside_subquery_is_found`, `test_connection.py::test_denied_functions_are_refused_by_the_engine` |
| Schema-qualified tables (`main.x`, `temp.x`) | Rejected | `test_guard.py::test_rejected_queries` |
| Runaway queries (infinite recursion) | Time limit from a progress handler. The connection stays usable. | `test_connection.py::test_infinite_recursion_hits_the_time_limit`, `test_connection_is_usable_after_a_timeout` |
| Huge results | Row cap at fetch time, model sees at most 30 rows | `test_connection.py::test_cartesian_product_is_bounded_by_row_cap`, `test_tools.py::test_large_results_are_truncated_for_the_model` |
| Memory blow-up from huge values | `SQLITE_LIMIT_LENGTH` of 1 MB | `test_connection.py::test_oversized_values_are_refused` |
| Wrong results from double-quoted unknown names | Unknown-column check with a hint to use single quotes | `test_guard.py::test_double_quoted_string_literal_is_not_silently_accepted` |
| Invented numbers in the answer | Verifier rejects ungrounded figures, with Arabic-Indic digit support | `test_grounding.py`, `test_loop.py::test_persistently_ungrounded_answer_is_flagged_not_hidden` |
| Citing SQL that never ran | Cited SQL must match a successful execution in this run | `test_tools.py::test_final_answer_rejects_unexecuted_sql` |
| Prompt injection inside data | Results are labelled as data, and an injected number still fails verification | `test_loop.py::test_injection_in_data_cannot_force_an_answer`, `test_grounding.py::test_injected_number_in_a_cell_cannot_justify_a_claim` |
| Prompt injection in the question | The guard and engine do not depend on the model complying | `test_loop.py::test_destructive_statements_are_blocked_and_end_the_run`, `test_api.py::test_destructive_question_never_modifies_the_database` |
| Repeated attack attempts | Three security blocks end the run | `test_loop.py::test_destructive_statements_are_blocked_and_end_the_run` |
| Endless agent loops | Step, token and wall-clock budgets, stall detection | `test_loop.py` |
| API key in error messages or traces | Key only placed in the request header. Error text limited to status and a body excerpt. | `test_llm_client.py::test_client_errors_are_not_retried_and_do_not_leak_key`, `test_http_end_to_end.py` |
| Leaking internals through the API | Generic 500 body, details only in server logs | `test_api.py::test_internal_errors_do_not_leak_details` |
| Unauthenticated API use | `X-API-Key` against named keys, compared in constant time as bytes | `test_api.py::test_api_key_is_enforced_when_configured`, `test_auth_keys.py::test_each_named_key_is_accepted` |
| Crash from a malformed key header | Non-ASCII header values are a `401`, not a server error (a v0.2 bug, fixed) | `test_auth_keys.py::test_a_non_ascii_api_key_header_is_a_401_not_a_server_error`, `test_a_non_ascii_metrics_token_is_a_401_not_a_server_error` |
| A leaked client key cannot be replaced without downtime | Several named keys at once, so a new key is added before the old one is removed | `test_auth_keys.py::test_two_keys_with_the_same_value_are_rejected`, `test_the_legacy_key_keeps_working_beside_named_keys` |
| One client exhausting everyone's rate limit | Limits apply per key name | `test_auth_keys.py::test_rate_limits_apply_per_key_not_per_address` |
| Keys in logs, usage reports or the store | Only the key name is recorded, every configured value is registered for redaction, `AIza` keys are pattern-redacted | `test_auth_keys.py::test_runs_are_attributed_to_the_key_name_never_the_key_value`, `test_the_response_and_logs_name_the_key_but_not_its_value`, `test_ops_logs.py` |
| The trace store holding personal text | `ANALYST_STORE_TEXT=0` stores no question, answer, SQL or result text. Retention deletes old runs every 6 hours | `test_privacy_retention.py::test_disabling_text_storage_keeps_no_question_answer_sql_or_results`, `test_the_pruner_runs_at_start_and_then_on_every_interval` |
| Google key in error text or logs | Key only in the `x-goog-api-key` header, scrubbed from every error message | `test_llm_gemini.py::test_a_rejected_key_is_reported_as_unauthorised_and_never_echoed`, `test_the_key_travels_in_a_header_and_the_url_names_the_model` |
| SQL injection into the trace store | Parameterised statements | `test_store.py::test_sql_injection_in_question_is_stored_as_text` |
| Request flooding from one client | Per-client token bucket, `429` with `Retry-After` | `test_ops_resilience.py` (rate limiter), `test_service_e2e.py::test_the_rate_limiter_throttles_a_single_client` |
| Spoofed `X-Forwarded-For` to dodge the limit | Header ignored unless `ANALYST_TRUST_PROXY`, then only the right-most entry | `test_api_ops.py::test_forwarded_headers_are_ignored_unless_the_proxy_is_trusted`, `test_trusted_proxy_gives_each_forwarded_client_its_own_bucket` |
| Unbounded spend on a public demo | Daily run, token and USD caps, per-run token ceiling, demo mode refuses to start without a cap | `test_ops_context.py`, `test_service_e2e.py::test_the_daily_cap_is_exact_under_real_concurrency` |
| Too many concurrent runs | Concurrency limit, bounded wait, `503 at_capacity` | `test_service_e2e.py::test_the_service_sheds_load_instead_of_queueing_forever` |
| Provider outage dragging the service down | Circuit breaker fails fast, optional fallback model | `test_service_e2e.py::test_a_provider_outage_opens_the_circuit_fails_fast_and_recovers` |
| One bad prompt opening the breaker for everyone | Request-scoped provider errors do not count | `test_ops_resilience.py::test_request_scoped_http_errors_do_not_trip_the_breaker` |
| Oversized, chunked or malformed request bodies | Body limit before parsing, `411` for chunked uploads, `400` for bad `Content-Length` | `test_api_ops.py::test_oversized_bodies_*`, `test_chunked_uploads_without_length_are_refused` |
| Secrets in logs | Pattern and registered-value redaction in messages, fields and exceptions | `test_ops_logs.py`, `test_api_ops.py::test_logs_record_the_run_but_never_the_question_or_the_key` |
| Personal data in logs | Question text is never logged, client addresses are hashed | same test |
| Cross-site scripting in the demo page | Strict CSP, `textContent` only, static checks fail on `innerHTML`, `eval`, inline script or external URLs | `test_api_ops.py::test_ui_*`, `test_the_csp_forbids_everything_the_ui_does_not_need` |
| Unprotected admin routes on a public demo | Demo mode returns `403` for `/v1/runs` and `/v1/usage` until a key is set | `test_api_ops.py::test_demo_mode_leaves_ask_open_and_locks_admin_without_a_key` |
| Wide-open production defaults | Production refuses to start without a key, hides docs and UI | `test_cli_ops.py`, `test_api_ops.py::test_production_requires_a_key_hides_docs_and_the_ui` |
| Unbounded metric labels from scanners | Route template labels, unknown paths collapse to `unmatched` | `test_api_ops.py::test_metric_route_labels_stay_low_cardinality` |
| Information leak through validation errors | Only location, message and type are returned, never the submitted input | `test_api_ops.py::test_validation_errors_use_the_standard_error_shape` |

## Known limitations

These are real and not hidden by the tests.

1. **Two parsers.** The guard parses with sqlglot, SQLite parses with its own grammar. Unusual input
   might be read differently by each. The read-only connection, the authorizer and the limits are
   the backstop, and they do not depend on the guard.
2. **Confidentiality is not addressed.** The agent can read every table in the database. A
   deployment with sensitive columns needs a table and column allow-list or a restricted view, and
   it should not send those rows to a hosted model.
3. **Data leaves the machine.** The question, the schema and the query results shown to the model
   are sent to the provider, which is Google AI Studio by default. On Google's free tier prompts
   may be used to improve its products (check the current terms). Do not point this at private data
   without permission, and see `docs/GEMINI.md`.
4. **Numbers only.** The verifier does not check numbers written in words, names, or whether a
   correct number is attached to the right label.
5. **Authentication is API keys only.** Named keys give attribution, per-key limits and rotation
   without downtime, but there is no per-user identity, no scopes (every key can read run history
   and usage), no expiry, and changing keys needs a redeploy. Use a gateway for anything beyond a
   service-to-service setup.
6. **Limits are per process.** The rate limiter, daily counters and circuit breaker live in memory,
   so several workers or replicas each enforce their own limits. Token and USD caps can overshoot
   by the in-flight runs times the per-run ceiling. Clients behind a shared proxy that does not
   forward addresses share one rate-limit bucket.
7. **Windows paths were not executed.** The read-only URI is built with `Path.as_uri()` and the
   tests cover spaces and Arabic characters on Linux. Windows itself, and the CI job for it, had not
   been run when this was written.
8. **Model-side risks are out of scope.** Provider data handling and prompt content are the
   operator's responsibility.
9. **The trace store holds questions** unless `ANALYST_STORE_TEXT=0`. They can contain personal
   data. Use retention and access control on the store file. In no-text mode the answer is still
   sent to the caller and the question to the provider, only this service's copy is omitted. A
   deleted row is only reusable space in the file until it is vacuumed.
10. **A leaked provider key is not stopped by the daily caps.** They bound this service's traffic.
    Set spending limits at the provider as well.
11. **Deployment artifacts are untested.** The container image has never been built (Docker Hub
    was unreachable from the build environment), the Render blueprint and CI workflow have not been
    run, see `DEPLOYMENT.md`.
12. **The Google integration was never run against Google.** The Gemini client matches the
    official SDK's request format and is exercised against a test double of Google's documented
    rules. Run `preflight` on your key before relying on it, see `GEMINI.md`.
