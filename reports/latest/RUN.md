# Run 20261217T172959Z-8a20b0

Pipeline `payments_radar`: **succeeded** in 11.1s. Task counts: cached 12, succeeded 3

| Task | Agent | Status | Attempts | Seconds | Parent | Key metrics |
|---|---|---|---:|---:|---|---|
| collect_complaints | cfpb_complaints | succeeded | 1 | 10.1 |  | records=104609, months=36, first_month=2023-12, last_month=2026-11, available=140402 |
| crawl_enforcement | enforcement_crawler | cached | 0 | 0.0 |  | listing_pages=17, failed_pages=0, actions=386 |
| validate | validator | cached | 0 | 0.0 |  | input_rows=104609, valid_rows=104609, quarantined=0, duplicates_removed=0, invalid_rate=0.0 |
| scout | enforcement_scout | cached | 0 | 0.0 |  | actions_considered=386, matched_to_top_companies=38, selected=60, spawned_tasks=6 |
| spikes | spike_detector | cached | 0 | 0.0 |  | companies_scanned=37, months=35, spikes=61, companies_with_spikes=25 |
| relief | relief_model | cached | 0 | 0.0 |  | status=ok, train_rows=76446, test_rows=26566, train_months=2023-12 to 2026-03, test_months=2026-04 to 2026-11 |
| link | enforcement_linker | cached | 0 | 0.0 |  | companies=698, with_enforcement=15, top_with_enforcement=8 |
| report | reporter | succeeded | 1 | 1.0 |  | summary_writer=template, summary_drafts=0 |
| critic | critic | succeeded | 1 | 0.0 |  | numbers_checked=126, score=1.0 |
| scout.detail_00 | enforcement_detail | cached | 0 | 0.0 | scout | parsed=10 |
| scout.detail_01 | enforcement_detail | cached | 0 | 0.0 | scout | parsed=10 |
| scout.detail_02 | enforcement_detail | cached | 0 | 0.0 | scout | parsed=10 |
| scout.detail_03 | enforcement_detail | cached | 0 | 0.0 | scout | parsed=10 |
| scout.detail_04 | enforcement_detail | cached | 0 | 0.0 | scout | parsed=10 |
| scout.detail_05 | enforcement_detail | cached | 0 | 0.0 | scout | parsed=10 |
