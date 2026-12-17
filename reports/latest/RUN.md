# Run 20261217T171014Z-db894f

Pipeline `payments_radar`: **succeeded** in 266.4s. Task counts: succeeded 15

| Task | Agent | Status | Attempts | Seconds | Parent | Key metrics |
|---|---|---|---:|---:|---|---|
| collect_complaints | cfpb_complaints | succeeded | 1 | 241.0 |  | records=175446, months=36, first_month=2023-12, last_month=2026-11, available=179837 |
| crawl_enforcement | enforcement_crawler | succeeded | 1 | 17.1 |  | listing_pages=17, failed_pages=0, actions=386 |
| validate | validator | succeeded | 1 | 1.6 |  | input_rows=175446, valid_rows=42425, quarantined=0, duplicates_removed=133021, invalid_rate=0.0 |
| scout | enforcement_scout | succeeded | 1 | 0.3 |  | actions_considered=386, matched_to_top_companies=38, selected=60, spawned_tasks=6 |
| spikes | spike_detector | succeeded | 1 | 0.4 |  | companies_scanned=23, months=36, spikes=20, companies_with_spikes=8 |
| relief | relief_model | succeeded | 1 | 1.6 |  | status=ok, train_rows=35313, test_rows=6513, train_months=2023-12 to 2026-04, test_months=2026-05 to 2026-12 |
| link | enforcement_linker | succeeded | 1 | 0.5 |  | companies=516, with_enforcement=15, top_with_enforcement=8 |
| report | reporter | succeeded | 1 | 1.9 |  | summary_writer=template, summary_drafts=0 |
| critic | critic | succeeded | 1 | 0.0 |  | numbers_checked=126, score=1.0 |
| scout.detail_00 | enforcement_detail | succeeded | 1 | 10.1 | scout | parsed=10 |
| scout.detail_01 | enforcement_detail | succeeded | 1 | 9.4 | scout | parsed=10 |
| scout.detail_02 | enforcement_detail | succeeded | 1 | 9.3 | scout | parsed=10 |
| scout.detail_03 | enforcement_detail | succeeded | 1 | 9.7 | scout | parsed=10 |
| scout.detail_04 | enforcement_detail | succeeded | 1 | 9.7 | scout | parsed=10 |
| scout.detail_05 | enforcement_detail | succeeded | 1 | 9.5 | scout | parsed=10 |
