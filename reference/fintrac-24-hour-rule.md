---
id: fintrac-24-hour-rule
title: The 24-hour rule, summary
publisher: FINTRAC
source_url: https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/24hour/1-eng
accessed: 2026-12-28
summary_note: Short summary written for Mailo v2 from docs/research/memory-and-lean-policies.md Part B (page read 2026-12-28; page updated 2023-10-23, rule in force since 2021-06-01). Quoted phrases are FINTRAC's. Not legal advice.
---

## Window definition

The window is a "static 24-hour window" that the reporting entity defines in its policies, for
example "9 am Monday to 8:59 am Tuesday". "The period cannot exceed 24 hours." It is a fixed window
that partitions time, not a sliding window: "One transaction cannot overlap multiple 24-hour
windows." The window's start and end must be written in the entity's policies and in a report field.

## What is aggregated

Transactions of any size are added up, including those under $10,000, when the same aggregation type
applies: the same conductor, the same third party ("on behalf of") or the same beneficiary. A person
who holds different roles (conductor in one transaction, third party in another) is not aggregated
unless the beneficiary matches.

## One report or several

Where all the aggregated transactions are the same, one report is enough. Where some transactions
are shared between groups, every overlapping report is required.

## Which reports use it

The rule applies to large cash (ref:fintrac-lctr), large virtual currency (ref:fintrac-lvctr) and
electronic funds transfer (ref:fintrac-eftr) reports. Splitting deposits to stay under the threshold
(structuring) does not avoid the duty when the amounts fall in one window.
