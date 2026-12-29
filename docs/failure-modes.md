# Failure modes

What can go wrong and how the design answers. The reasons are in
[ADR 0001](adr/0001-stack-and-tenancy.md), [ADR 0002](adr/0002-webhook-intake-and-reconciliation.md),
[ADR 0003](adr/0003-shopify-cost-budget.md) and [ADR 0004](adr/0004-woocommerce-client.md), with links to the official
pages (checked on 2026-12-28).

**Status.** "Tested" links to the test that proves the handling. "Planned" means that the handling is not complete and
not proven. Each issue updates its own rows, and [#9] checks that none is left.

The worker rows are tested with a fake reader. The rows of the tokens, of the platform clients and of the whole way from
an event to the model are tested with a fake Shopify and a fake WooCommerce over TLS on this machine. The WooCommerce
mapper is tested with synthetic JSON in the form that the source of WooCommerce shows. Nothing was tested with a real shop.

## Tenants and secrets

| Id | Failure | What goes wrong | Planned handling | Test comes with | Status |
|---|---|---|---|---|---|
| F01 | A query has no tenant filter | Another tenant's orders are shown | Forced row level security; no tenant set means no rows | [#2] | [tested](../tests/test_tenancy.py) (`TenantIsolationTest`) |
| F02 | A new table has no policy | The table is open to every tenant | A test lists all tables and fails if a policy is missing | [#2] | [tested](../tests/test_tenancy.py) (`PolicyCheckTest`) |
| F03 | A pooled connection keeps the last tenant | The next request reads as the wrong tenant | The tenant is set per transaction and ends with it | [#2] | [tested](../tests/test_tenancy.py) (`TenantTransactionTest`) |
| F04 | A token appears in a log or an error | Anyone who reads the log can read the shop | Secret values have a masked text form; bodies are not logged; an error that the connector raises holds no secret, in its text or in a local variable of its traceback | [#5] | [tested](../tests/test_tokens.py) (`SecrecyTest`; `TokenTest` searches every log), [tested](../tests/test_shopify_oauth.py) (settings), [tested](../tests/test_secret_box.py) (keys) |
| F05 | A stored token is copied to another row | One shop's token is used for another shop, or one kind of secret as another | Tenant, shop and kind are inside the encrypted text and are checked | [#5] | [tested](../tests/test_tokens.py) (`AtRestTest`) |
| F06 | Two processes refresh a token at once | Each result retires the other; the shop is locked out | One lock per shop, also for the first token; the second caller finds the new token | [#5] | [tested](../tests/test_tokens.py) (`LockTest`, with real processes) |
| F07 | The answer to a refresh is lost | The new pair is unknown | Retry with the stored refresh token, which is still valid; the same after a crash before the commit | [#5] | [tested](../tests/test_tokens.py) (`LostAnswerTest`) |
| F08 | The merchant removes the access | Endless retries | The shop is stopped after one request and reported as "authorize again"; a new authorization is the way back | [#5] | [tested](../tests/test_tokens.py) (`RevokedTest`, `WorkerTest`) |
| F34 | Key rotation or a data migration runs without a tenant | It changes no row and reports success; after the old key is removed, no token can be read | The job goes shop by shop with the tenant set; the old key is removed only after a count, and the job names the key that may go | [#5] | [tested](../tests/test_rotate_keys.py) (`RotationTest`) |
| F35 | Key rotation and a refresh touch one shop at once | The old token pair replaces the new one | The rotation job takes the same lock as the token provider | [#5] | [tested](../tests/test_rotate_keys.py) (`RotationTest`) |
| F57 | A slow read with the old token is refused after a new authorization | The shop is stopped again although its new token works | The worker's update holds only for the authorization number that it saw at the claim | [#5] | [tested](../tests/test_worker.py) (`FailureTest`) |
| F58 | The client secret of the app is wrong | Every shop would wait for a new authorization that is not needed | The class `setup` never stops a shop | [#5] | [tested](../tests/test_tokens.py) (`RevokedTest`) |
| F59 | The token endpoint answers one byte at a time, or a process freezes with the lock | All token callers of the shop wait for ever | One deadline for the whole request; Postgres ends an idle transaction | [#5] | [tested](../tests/test_platform_http.py) (`DeadlineTest`), [tested](../tests/test_tokens.py) (`LostAnswerTest`) |
| F60 | A shop name leads to another host, or an answer redirects there | The client secret or a token goes to a stranger | The name is checked before each use; certificates are checked; no redirect is followed | [#5] | [tested](../tests/test_shopify_oauth.py) (`ShopNameTest`), [tested](../tests/test_platform_http.py) (`PlatformHttpTest`) |

### Issue #5, "Done when"

| Done when | Test |
|---|---|
| Two parallel callers cause one token request, also for the first token and during a new authorization | [`test_tokens.py`](../tests/test_tokens.py): `test_two_processes_cause_one_refresh`, `test_two_processes_cause_one_first_token` (real processes), `test_callers_during_a_new_authorization_wait_and_use_its_token` |
| A lost answer during a refresh does not lock the shop out | `test_tokens.py`: `test_answer_lost_after_shopify_made_the_new_pair`, `test_process_killed_between_the_answer_and_the_commit` (SIGKILL), `test_database_too_slow_after_the_request` |
| A revoked grant is reported as "authorize again", not retried for ever | `test_tokens.py`: `test_revoked_grant_stops_the_shop_after_one_request`, `test_events_wait_for_the_new_authorization_and_go_on` |
| No token or secret appears in a log line or an error | `test_tokens.py`: `test_every_kind_of_failure`; `check_log` and `fails` in [`token_support.py`](../tests/token_support.py) search the logs and the tracebacks of all token tests; `test_no_error_shows_a_secret_in_a_traceback` in [`test_shopify_oauth.py`](../tests/test_shopify_oauth.py) and [`test_secret_box.py`](../tests/test_secret_box.py) |
| Key rotation changes the rows of every shop; the old key is removed only after a count shows that no row uses it | [`test_rotate_keys.py`](../tests/test_rotate_keys.py): `test_every_row_of_every_shop_of_every_tenant`, `test_command`, `test_list_in_the_wrong_order_names_the_new_key_as_the_one_to_remove`, `test_one_key_means_nothing_can_be_removed` |
| Key rotation during a refresh does not bring the old pair back | `test_rotate_keys.py`: `test_rotation_during_a_refresh`, `test_refresh_during_a_rotation` |
| A token copied to the row of another shop is refused | `test_tokens.py`: `test_token_copied_to_another_shop_is_refused`, `test_kinds_of_one_shop_cannot_be_swapped` |

## Webhook intake

| Id | Failure | What goes wrong | Planned handling | Test comes with | Status |
|---|---|---|---|---|---|
| F09 | The body was changed or the secret is wrong | False events enter | Signature over the raw bytes, constant-time compare, 401 | [#3] | [tested](../tests/test_intake.py) (`SignatureTest`) |
| F10 | The secret is being rotated | Good events are refused | The old and the new secret are both accepted | [#3] | [tested](../tests/test_intake.py) (`SignatureTest`) |
| F11 | A valid body comes with a forged shop or topic header | An event is stored for the wrong shop | The event only causes a read with that shop's own token; a delete needs a read as proof, and an order outside the visible window is never marked as gone | [#4] | [tested](../tests/test_worker.py) (`GoneTest`) |
| F12 | The same delivery comes twice | Double work | Unique delivery key; the second one gets 200 and stores nothing | [#3] | [tested](../tests/test_intake.py) (`DuplicateTest`) |
| F13 | Two WooCommerce orders share one delivery id | The second event is dropped as a duplicate | The key also holds the resource id and the modified time | [#3] | [tested](../tests/test_intake.py) (`DuplicateTest`) |
| F14 | The sender's time limit passes | The delivery counts as failed | The intake stores and answers; all other work comes later | [#3] | [tested](../tests/test_intake.py) (`NoProcessingTest`) |
| F15 | The database is down during a delivery | The event is lost | 503, never a false 200; Shopify sends again, reconciliation covers WooCommerce | [#3] | [tested](../tests/test_intake.py) (`DatabaseFailureTest`) |
| F36 | A WooCommerce delete event has no modified time | The insert fails, or duplicates are not caught | The fixed text `none` stands in the key | [#3] | [tested](../tests/test_intake.py) (`DuplicateTest`) |
| F47 | The database connection goes silent, also during the commit | Request threads wait for ever and the intake stops | One deadline in the client over all database work, then 503; an event that was stored anyway is found as a duplicate | [#3] | [tested](../tests/test_intake.py) (`SilentDatabaseTest`) |
| F48 | Many senders open a connection and stop sending | No place is left for real deliveries | A connection limit and a short timeout; a proxy in front must do the rest | [#3] | [tested](../tests/test_intake.py) (`SlowSenderTest`), without a proxy |

## Worker

| Id | Failure | What goes wrong | Planned handling | Test comes with | Status |
|---|---|---|---|---|---|
| F16 | Events come in the wrong order | An old state replaces a new one | The worker reads the current state; an older one is not applied | [#4] | [tested](../tests/test_worker.py) (`NewerStateTest`) |
| F17 | The process stops between two steps | Half of a change is stored | One transaction for the change and the event; the lease ends and the event is claimed again | [#4] | [tested](../tests/test_worker.py) (`ProcessTest`, `LeaseTest`) |
| F18 | A slow worker loses its lease | Two workers apply one event | Every status change needs the current claim token; otherwise the model changes are rolled back too | [#4] | [tested](../tests/test_worker.py) (`LeaseTest`) |
| F19 | One event always fails | It blocks the queue or is retried for ever | 20 tries over about 6 h (11.4 h at most), so an outage of about 3 h needs no person; then the dead-letter list; replay by hand | [#4] | [tested](../tests/test_worker.py) (`FailureTest`, `ReplayTest`) |
| F20 | One shop sends very many events | Other shops wait | The shop served longest ago comes first; budgets are per shop, and a read without points gives up at once | [#6] | [tested](../tests/test_shopify_client.py) (`TwoShopsTest`), [tested](../tests/test_router_functions.py) (claim) |
| F37 | An event kills the worker process | It is claimed again for ever | `attempts` goes up at claim time; the claim step moves it to the dead-letter list, and the next claim logs the count | [#4] | [tested](../tests/test_worker.py) (`ProcessTest`) |
| F38 | A shop is paused while events wait | They use up their tries and go to the dead-letter list | The claim skips shops that are not active; a pause during a read gives the try back | [#4] | [tested](../tests/test_worker.py) (`FailureTest`) |
| F39 | An order line, variant or stock location is removed | The old child row stays live | Parent and children are written as one set; an incomplete list removes nothing | [#4] | [tested](../tests/test_worker.py) (`ChildrenTest`) |
| F40 | A deleted order is restored | It stays marked as gone | A successful read of a live resource clears `gone_at` | [#4] | [tested](../tests/test_worker.py) (`GoneTest`) |
| F41 | The platform answers with an older state than the event had | The event is closed and the change is missed | The read counts as stale and is retried, unless the copy already holds the change; dead as `stale_read` after the last try. Without a source time to compare, only reconciliation repairs it (see "Not covered") | [#4] | [tested](../tests/test_worker.py) (`StaleReadTest`) |
| F49 | A resource is deleted before it is stored, while a slower read is still open | The slow read inserts the deleted order as live | No row can remember the empty read, so the event is retried while an earlier read of the resource is open | [#4] | [tested](../tests/test_worker.py) (`GoneTest`) |
| F50 | Two workers read one stock item at once | A removed location comes back | One lock per item; an older read that lists an unknown location is retried | [#4] | [tested](../tests/test_worker.py) (`NewerStateTest`, `ChildrenTest`) |
| F51 | The platform throttles one event for ever | It goes round without a trace | A limited number of free waits, counted in the event; then each one uses up a try | [#4] | [tested](../tests/test_worker.py) (`FailureTest`) |
| F52 | The database is away or silent while the worker runs | The worker stops or hangs | A client-side deadline per connection; the loop waits and asks again | [#4] | [tested](../tests/test_worker.py) (`LoopTest`) |
| F53 | A worker freezes inside a transaction | Its locks block the order for every other worker | Postgres ends an idle transaction after the deadline | [#4] | [tested](../tests/test_worker.py) (`ProcessTest`) |
| F54 | The clock of the database steps back | A later read counts as older; a deleted order stays live | Reads are ordered by a number from one sequence, not by the clock | [#4] | [tested](../tests/test_worker.py) (`NewerStateTest`) |
| F55 | A variant moves to another product while an old read of the first one is open | The old read takes it back, and it is later marked as gone | Only a read with a higher number moves a variant; if no row can tell, the event is retried | [#4] | [tested](../tests/test_worker.py) (`ChildrenTest`) |
| F56 | A partial stock list does not contain the location of the event | The event is closed and the change is missed | The event is retried as `partial_read` | [#4] | [tested](../tests/test_worker.py) (`ChildrenTest`) |

### Issue #4, "Done when"

All tests are in [`tests/test_worker.py`](../tests/test_worker.py).

| Done when | Test |
|---|---|
| Stopped between two steps, the next run gives the right state | `test_killed_between_claim_and_apply`, `test_killed_between_the_model_and_the_commit` (real processes, SIGKILL) |
| An older update after a newer one changes nothing | `test_older_update_after_a_newer_one_changes_nothing`, `test_any_order_of_arrival_gives_the_same_state` |
| A failing event ends in the dead-letter list and can be replayed | `test_failing_event_ends_dead_and_can_be_replayed` |
| Two workers never apply the same event at the same time | `test_parallel_workers_apply_every_event_once` |
| A worker that lost its lease changes nothing | `test_no_way_to_let_go_works_without_the_token`, `test_lease_lost_during_a_slow_read_keeps_the_result_of_the_other_worker` |
| An event that kills the worker ends in the dead-letter list | `test_event_that_kills_the_worker_ends_dead` |
| Events of a paused shop wait and lose no try | `test_paused_shop_waits_and_goes_on`, `test_pause_during_a_read` |
| A removed child does not stay live, an incomplete list removes nothing | `test_removed_order_line`, `test_incomplete_order_removes_no_line`, `test_removed_variant_and_incomplete_product`, `test_removed_stock_location_and_incomplete_list` |
| A trashed order is gone, a restored one is live | `test_trashed_order_is_gone_and_a_restored_one_is_live` |
| A forged delete does not mark an order as gone | `test_forged_delete_of_an_existing_order`, `test_forged_delete_outside_the_visible_window` |
| A read that is older than the event is retried | `test_stale_read_is_retried` |

## Platform clients and mapping

| Id | Failure | What goes wrong | Planned handling | Test comes with | Status |
|---|---|---|---|---|---|
| F21 | Shopify throttles inside an HTTP 200 | An empty answer looks like a success | `errors` is checked first; retry after the time the budget needs | [#6] | [tested](../tests/test_shopify_client.py) (`ThrottleTest`) |
| F22 | The platform retires the pinned version | Fields change silently | The version header of each answer is compared; a difference raises an alert | [#6] | [tested](../tests/test_shopify_client.py) (`VersionTest`) |
| F23 | Access to orders is missing | Empty data looks like "all orders are gone" | An access error is a connection fault and never marks a row as gone | [#6] | [tested](../tests/test_shopify_client.py) (`ErrorTest`) for Shopify, [tested](../tests/test_woocommerce_client.py) (`NotFoundTest`, `AccessTest`) for WooCommerce |
| F24 | A status is new or unknown | A wrong guess enters the reports | Stored as `unknown` with the source value, and a warning in the log | [#7] | [tested](../tests/test_mappers.py) (`StatusTest`), [tested](../tests/test_worker.py) (`MapperErrorsTest`) |
| F25 | Money passes through a float | Totals differ by a cent | `Decimal` and `numeric` only; an amount that is not a text is refused | [#7] | [tested](../tests/test_mappers.py) (`MoneyTest`) |
| F26 | A payload holds personal fields | Personal data is stored | Field lists at intake and in the mappers; everything else is dropped | [#7] | [tested](../tests/test_intake.py) (intake), [tested](../tests/test_mappers.py) (`PersonalFieldTest`), [tested](../tests/test_readers.py) (`EndToEndTest`, every table) |
| F42 | A WooCommerce product event carries a variation id | A variation is stored as a product | The parent product is read and applied; a deleted variation is marked as gone and leads to its stored parent; a partial list without the variation is retried | [#7], [#16] | [tested](../tests/test_worker.py) (`VariationTest`), [tested](../tests/test_readers.py) (`InterfaceTest`); the client comes with [#16], [tested](../tests/test_woocommerce_client.py) (`VariationTest`) |
| F61 | Several processes read one shop at once | Together they ask for more than the platform allows | One count in Postgres; the cost is reserved before a request and corrected after it | [#6] | [tested](../tests/test_budget.py) (`SettleTest`, `LockTest`), [tested](../tests/test_shopify_client.py) (`TwoShopsTest`, with real processes) |
| F62 | A process dies during a request | Its points are held back for ever, or used twice | The reservation ends by itself and counts as used until the next answer | [#6] | [tested](../tests/test_budget.py) (`SettleTest`), [tested](../tests/test_shopify_client.py) (`TwoShopsTest`, SIGKILL) |
| F63 | A list repeats a page or a cursor | The read never ends | Each page must bring something new; a list that reaches 25,000 objects is an error, never a whole list | [#6] | [tested](../tests/test_shopify_client.py) (`ListingTest`) |
| F64 | A resource changes between two pages of its children | A child is missed and counts as removed | The parent is compared on each page; a difference ends the read, and it is tried again | [#6] | [tested](../tests/test_shopify_client.py) (`ReadTest`) |
| F65 | A query costs more than one query may | It is retried for ever | It fails at once as `permanent`, and the log names the query | [#6] | [tested](../tests/test_shopify_client.py) (`ErrorTest`, `QueryTest`) |
| F66 | A token gets old during a long read, after it was replaced once | The shop is stopped although it works | The refusal of an expired token is never final | [#6] | [tested](../tests/test_shopify_client.py) (`TokenRefusalTest`) |
| F67 | One page of a list cannot be used | The next try goes on behind it, and its rows look gone | The place in the list moves only after the whole page was read | [#6] | [tested](../tests/test_shopify_client.py) (`ListingTest`) |
| F68 | A platform leaves out a field or changes its type | A default value looks like real data | An error that names the field, never its value; the event is dead and can be replayed | [#7] | [tested](../tests/test_mappers.py) (`OrderTest`, `ProductTest`, `StockTest`), [tested](../tests/test_readers.py) (`EndToEndTest`) |
| F69 | The worker has no reader for the platform of a shop | Its events use up their tries | The event waits up to 1 h and loses no try; one warning per shop and process | [#7] | [tested](../tests/test_worker.py) (`MapperErrorsTest`), [tested](../tests/test_readers.py) (`WooCommerceEndToEndTest`) |
| F70 | A WooCommerce product is deleted without the trash | Only its variations send an event, and the product stays live | After a delete event of a variation, an empty read of its product marks the product too | [#7] | [tested](../tests/test_worker.py) (`VariationTest`); the rest is in "Not covered" |
| F71 | A WooCommerce product or variation is deleted while an event with another id reads the same product | The slow read brings the product back, or the delete is lost | The delete is retried while an earlier product read of the shop is open, or if the variation was stored after the claim | [#7] | [tested](../tests/test_worker.py) (`VariationTest`) |
| F72 | One line of a WooCommerce order has an amount and no units, or a price was typed as `.5` | The whole order or product is lost | The line has no unit price; the typed price is read | [#7] | [tested](../tests/test_mappers.py) (`MoneyTest`), [tested](../tests/test_worker.py) (`MapperErrorsTest`) |
| F73 | A WooCommerce shop answers "invalid ID" for something that exists, or without a valid key | A live order is marked as gone | The list must confirm it with a total of zero | [#16] | [tested](../tests/test_woocommerce_client.py) (`NotFoundTest`), [tested](../tests/test_readers.py) (`WooCommerceEndToEndTest`) |
| F74 | A plugin, a proxy or a maintenance page answers in place of the REST API, also with status 200 | The page counts as "no data", or stops the shop | Only a status together with a code of WooCommerce proves something; all else is temporary | [#16] | [tested](../tests/test_woocommerce_client.py) (`NotFoundTest`, `ErrorTest`) |
| F75 | Orders are deleted while a WooCommerce list is read | All others move up, and one is skipped | Oldest first; each page must start with a row that is known, or the read goes back | [#16] | [tested](../tests/test_woocommerce_client.py) (`ListingTest`) |
| F76 | A WooCommerce shop does not show an object that it counts | It looks gone | The page is marked `hidden`, and the list is not whole | [#16] | [tested](../tests/test_woocommerce_client.py) (`ListingTest`, `VariationTest`) |
| F77 | Several processes read one small shop at once | The server of the shop gets too slow for its customers | One pace per shop in Postgres; a pause that the shop asks for holds for all | [#16] | [tested](../tests/test_request_pace.py), [tested](../tests/test_woocommerce_client.py) (`PaceTest`, with real processes) |
| F78 | A WooCommerce shop does not obey `offset` or `order` | The list never ends, or is not whole | Each page must rise in the order that was asked for. Bad pages are counted, and after more than 10 the list is an error | [#16] | [tested](../tests/test_woocommerce_client.py) (`ListingTest`) |
| F79 | A list of variations looks whole but lacks the live variation of the event | The worker marks it as gone | A temporary error; after a real delete the next try gets the proof | [#16] | [tested](../tests/test_woocommerce_client.py) (`VariationTest`), [tested](../tests/test_readers.py) (`WooCommerceEndToEndTest`) |
| F80 | A draft product has no creation time in GMT | A list by creation time leaves it out, and it looks gone | Products can only be listed as a whole by id | [#16] | [tested](../tests/test_woocommerce_client.py) (`ListingTest`) |
| F81 | An answer holds a number or a date that Python cannot hold | An unexpected error in place of a clear one | It counts as an answer that cannot be used, or as no `Retry-After` | [#6], [#16] | [tested](../tests/test_shopify_client.py) (`ErrorTest`), [tested](../tests/test_woocommerce_client.py) (`ErrorTest`) |

### Issue #7, "Done when"

| Done when | Test |
|---|---|
| The same synthetic order from both platforms gives the same common order apart from the source fields | [`test_mappers.py`](../tests/test_mappers.py): `test_both_platforms_give_the_same_common_order` |
| Money never passes through a float | `test_mappers.py`: `test_no_float_anywhere`, `test_amount_that_was_a_float_is_refused`, `test_unit_price_is_before_discounts_and_not_the_float_of_woocommerce` |
| An unknown status is kept and reported, not guessed | `test_mappers.py`: `test_unknown_status_is_kept_and_not_guessed`; [`test_worker.py`](../tests/test_worker.py): `test_unknown_status_is_stored_and_reported` |
| A fixture with personal fields leaves none in the output | `test_mappers.py`: `test_fixture_with_personal_fields_leaves_none`; [`test_readers.py`](../tests/test_readers.py): `test_no_personal_field_reaches_any_table` |
| An event with a WooCommerce variation id updates the parent product and stores no false product | `test_worker.py`: `test_event_of_an_unknown_variation_updates_the_parent`, `test_deleted_variation_leads_to_the_stored_parent`; `test_mappers.py`: `test_variation_is_never_a_product`; `test_readers.py`: `test_woocommerce_client_with_the_mapper` |
| WooCommerce money keeps the decimals that the client asked for (`dp`) | `test_mappers.py`: `test_woocommerce_decimals_stay_as_they_were_sent` |

### Issue #6, "Done when"

All tests are in [`test_shopify_client.py`](../tests/test_shopify_client.py), if no other file is named.

| Done when | Test |
|---|---|
| The fake server never sees more cost than the budget allows | `test_two_processes_per_shop_never_ask_for_more_than_the_budget` (real processes, two shops); [`test_budget.py`](../tests/test_budget.py): `test_no_order_of_events_counts_too_high`, `test_many_callers_together_get_no_more_than_there_is` |
| A throttle answer is retried after the time that the budget needs | `test_throttle_is_retried_after_the_time_that_the_budget_needs`, `test_throttle_is_never_answered_at_once` |
| One busy shop does not slow another one down | `test_busy_shop_does_not_slow_another_one_down`, `test_frozen_holder_of_one_budget_does_not_stop_the_other_shop` |
| A different API version in the answer raises an alert | `test_other_version_raises_an_alert`, `test_missing_or_strange_version_raises_an_alert` |
| An access error inside an HTTP 200 is a connection fault and never counts as no data | `test_access_error_is_a_connection_fault`, `test_access_error_is_raised_for_every_resource_and_for_lists`, `test_errors_win_over_data` |
| A wait for the budget gives the try back | `test_wait_for_the_budget_gives_the_try_back` |
| The budget is shared by all processes | `test_processes_share_one_budget`, `test_request_of_another_process_on_its_way_counts`, `test_process_that_is_killed_during_a_request` (real processes) |

### Issue #16, "Done when"

All tests are in [`test_woocommerce_client.py`](../tests/test_woocommerce_client.py).

| Done when | Test |
|---|---|
| "Does not exist" comes only from an answer that proves it | `test_answers_that_prove_nothing`, `test_second_question_must_be_answered_well_too`, `test_object_that_the_shop_cannot_load_exists`, `test_product_that_does_not_exist_without_a_valid_key`, [`test_readers.py`](../tests/test_readers.py): `test_deleted_order_needs_a_proof`; `test_delete_event_marks_an_order_only_with_a_proof` |
| A wrong or revoked key stops the shop and is not retried for ever | `test_wrong_keys_stop_the_shop`, `test_event_waits_for_the_new_key`, `test_refusals_have_an_end_even_if_every_key_is_new` |
| A variation id leads to its parent, with all variations over all pages | `test_variation_leads_to_its_parent_with_all_variations`, `test_failure_on_any_page_is_never_half_a_list` |
| A list that changes loses no object without a report, and cannot go on for ever | `test_objects_that_go_away_hide_no_other_one`, `test_known_row_that_has_moved_is_no_anchor`, `test_objects_that_the_shop_cannot_show_are_reported`, `test_no_page_is_lost_after_any_error`, `test_list_that_always_loses_its_beginning`, `test_list_that_grows_for_ever`, `test_shop_that_does_not_obey_the_offset`, `test_shop_that_does_not_obey_the_order_of_updates_loses_nothing_quietly`, `test_draft_without_a_creation_time_is_not_left_out` |
| 429, 502, 503 and timeouts are temporary, and `Retry-After` is respected | `test_kinds_of_errors`, `test_read_ends_in_time`, `test_pause_that_the_shop_asks_for`, `test_throttle_gives_the_try_back`, `test_pause_reaches_the_other_processes` (real processes) |
| Money and quantities never pass through a float | `test_numbers_are_never_floats`, `test_order`, `test_amounts_keep_the_decimals_that_were_asked_for` |
| No key in an address, a log line or an error; no personal field reaches the caller | `check_secrets` and `fails` run in every test, `test_key_goes_into_the_header_and_nowhere_else`, `test_nothing_personal_comes_out`, `test_no_personal_field_and_nothing_unknown` |

## Reconciliation

| Id | Failure | What goes wrong | Planned handling | Test comes with | Status |
|---|---|---|---|---|---|
| F27 | A webhook never arrives | A change is missing and nobody knows | The change read finds and repairs it | [#8] | [tested](../tests/test_reconcile.py) (`LostWebhookTest`) |
| F28 | A change happens while pages are read | A row is skipped | The cursor never passes the first page (Shopify) or the last row read (WooCommerce), so the next change read brings the row; overlap; the daily full comparison | [#8] | [tested](../tests/test_reconcile.py) (`CursorTest`, `FirstLoadTest`) |
| F29 | A run stops half way | The next run starts too late | The cursor is saved only after a complete list without an open repair | [#8] | [tested](../tests/test_reconcile.py) (`CursorTest`) |
| F30 | An order is older than the visible window | It is reported as lost | Class "not visible", counted separately | [#8] | [tested](../tests/test_reconcile.py) (`FullTest`) |
| F31 | Stock changes without an event or a new modified time | Stock is wrong | Stock is compared in full | [#8] | [tested](../tests/test_reconcile.py) (`StockAndProductTest`) |
| F32 | The platform removes or disables a webhook | Only the slow path is left and nobody notices | The webhook list where the API shows it, and the "webhooks silent" signal | [#8] | [tested](../tests/test_reconcile.py) (`WebhookCheckTest`) |
| F43 | Two runs for one shop start at once | Double work and wrong counts | One advisory lock per shop; the second run does not start, and a run that lost its lock cannot write | [#8] | [tested](../tests/test_reconcile.py) (`LockTest`) |
| F44 | The source times go back, for example after a restore | Every repair is refused and the difference stays | Class "time went back": a second read confirms it, then the row is replaced and reported | [#8] | [tested](../tests/test_reconcile.py) (`FullTest`) |
| F45 | The shop address is wrong or leads to a restored site | Every row looks gone | Safety stop: too many missing rows are reported, not marked; variants and levels count too | [#8] | [tested](../tests/test_reconcile.py) (`FullTest`, `SafetyOfPartsTest`) |
| F46 | The first load stops half way | It starts again from zero | Progress is saved after each slice of time | [#8] | [tested](../tests/test_reconcile.py) (`FirstLoadTest`) |
| F82 | A shop has more objects than one list can show | The list ends early, or the run never ends | The list is split by time | [#8] | [tested](../tests/test_reconcile.py) (`LongListTest`) |
| F83 | An object is deleted while a repair writes it | It comes back as live | After the write, the run looks for a later delete event and reads again | [#8] | [tested](../tests/test_reconcile.py) (`DeleteEventTest`) |
| F84 | One object cannot be read | The whole run fails each time | It is reported as `unreadable`, and the run goes on; a temporary error counts only while the shop answers for other objects, and only after three runs | [#8] | [tested](../tests/test_reconcile.py) (`CursorTest`, `UnreadableTest`) |
| F85 | More change reads are due than one process can do | No full comparison ever starts | A full comparison that is an hour late goes first, then a change read | [#8] | [tested](../tests/test_reconcile.py) (`JobTest`) |
| F86 | A deleted object comes back from a backup, with an older source time | The copy keeps it as gone | "Time went back" covers rows that are gone too | [#8] | [tested](../tests/test_reconcile.py) (`FullTest`) |
| F33 | The fake server behaves unlike a real shop | Tests pass and the real run fails | A final run against real development stores; differences are written down | [#9] | planned |

### Issue #8, "Done when"

All in [test_reconcile.py](../tests/test_reconcile.py), except the last one.

| Line | Test |
|---|---|
| One webhook in ten is dropped, and the job ends with zero differences | `test_one_webhook_in_ten_is_lost_woocommerce`, `test_one_webhook_in_ten_is_lost_shopify` |
| Orders outside the window are "not visible" | `test_orders_outside_the_window_are_not_visible` |
| A second run changes nothing | `test_second_run_changes_nothing` |
| A removed or disabled webhook is reported; silence is reported | `test_removed_or_disabled_webhook_is_reported`, `test_changes_without_any_event_over_several_runs` |
| Two runs never overlap, and a crash blocks nothing | `test_two_runs_of_one_shop_never_overlap`, `test_killed_run_does_not_block_the_next_one`, `test_run_that_lost_its_lock_writes_nothing` |
| Source times that went back are repaired and reported | `test_source_times_that_went_back` |
| Too many rows look gone: none is marked | `test_too_many_rows_that_look_gone`, `test_limits_of_the_safety_stop` |
| An absent order in the last day of the window is not marked | `test_orders_outside_the_window_are_not_visible` |
| A first load goes on from the last complete slice | `test_load_that_stops_goes_on_from_the_last_complete_slice`, `test_process_that_is_killed_during_the_load` |
| An empty first page keeps the cursor | `test_empty_first_page_keeps_the_cursor` |
| The function that lists the shops | `ShopsDueTest`, and the checks of every router function in [test_router_functions.py](../tests/test_router_functions.py) |

## Not covered

- **A person with full access to the machine** can read the key and the database.
- **A lost refresh that is not repeated in time.** Shopify keeps the stored refresh token alive for a limited time after
  its first use ([ADR 0001](adr/0001-stack-and-tenancy.md#4-tokens-one-provider-per-shop)). If the database or this
  connector is away for longer, the shop must be authorised again. The same holds for a lost answer to an authorization
  code, and for a shop that asked for no token in 90 days.
- **A process that still has the old key list during a key rotation** can write a row with the old key after the count.
  So every process must have the new list first.
- **A key list in the wrong order.** The rotation cannot see it. It prints the ids; a person must compare them.
- **A WooCommerce key is not tried** when the shop is connected. The first read shows if it works.
- **A WooCommerce object that the shop cannot load** looks as if it did not exist if it is in the trash, is a variation,
  or has a status that the list leaves out ([ADR 0004](adr/0004-woocommerce-client.md#known-limits)).
- **A WooCommerce product with very many variations on a slow shop** cannot be read within the time of one read. Its
  events end in the dead-letter list. The numbers are in [ADR 0004](adr/0004-woocommerce-client.md#known-limits).
- **A clock of the database that jumps forward by more than about a second** makes the cost budget too high for a moment.
  Shopify then throttles, and the next answer corrects the count.
- **A shop that Shopify closed** (unpaid, locked) looks like an outage. Its events use up their tries and go to the
  dead-letter list. The log names the status.
- **An edit that removes something from a Shopify order.** Shopify does not say if its total still counts the removed
  units ([data model](data-model.md#which-total)). The parts are stored, and [#9] checks it on a real store.
- **A stock change in WooCommerce.** No event leads to a read of the stock. Only the full comparison stores it, once a
  day.
- **A WooCommerce product that is deleted without the trash and has no stored variation**, for example a simple product,
  sends no event. The same holds if the product still existed when the event of its last variation was handled. The
  product stays live until the full comparison of the day.
- **An order that is deleted after it left the visible window** stays in the copy as it was. The platform does not say
  that it is gone.
- **Many real deletes at once** (more than 10 rows and 10%) wait for a person, who starts `--accept-gone`. A few deletes
  in each of many change reads do not trigger the stop, because each run counts for itself. The worker has no such stop.
  Variants count as rows, so one or two deleted products with many variants can be enough. The stop comes again in each
  run until somebody starts `--accept-gone`. Until then a product that lost variants also keeps its old title, price and
  status in the copy, unless an event about it comes.
- **Webhooks that go to a wrong host.** The check of the WooCommerce webhooks compares the path only. "Webhooks silent"
  shows it after three change reads with changes. Lost stock events of Shopify are not part of that signal.
- **A wrong value at the source** is copied as it is. The connector compares; it does not judge the shop's data.
- **`Expect: 100-continue` with an empty body** gets no final answer from the web server. The connection is closed
  after the 15 s without traffic. A webhook always has a body, so no delivery is lost.
- **A very long chunk line** in a request without `Content-Length` costs the web server CPU time before the body limit
  applies. The proxy in front should send requests on with a `Content-Length`.
- **A platform that lags behind its own events, without a source time to compare.** After a delete event, a read can
  still show the order live. After a create event, a read can still be empty. Both events are closed (`applied` and
  `not_visible`), because the answer looks like a normal one: a delete event of WooCommerce has no time, and an empty
  read never has one. Only reconciliation repairs this.
- **A reader that ignores its timeout** holds its worker process. The event is safe, because its lease ends and another
  process takes it, but the hanging process needs a restart. The worker logs a read that took too long once it ends.
- **An outage of the database during a claim or an apply** can cost the event in hand one try.
- **Stock levels of a deleted product** stay live until their own event or the full comparison.
- **Loss of the database.** The model can be read again from the shops, but only as far back as the platform allows.
  Older orders would be lost, so a real deployment needs backups.
- **Retention of old events, removal of a shop's data after an uninstall and the Shopify privacy topics** are out of
  scope for v0.1.0. They must exist before a real merchant's shop is connected
  ([README](../README.md#open-points)).

[#2]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/2
[#3]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/3
[#4]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/4
[#5]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/5
[#6]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/6
[#7]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/7
[#8]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/8
[#9]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/9
[#16]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/16
