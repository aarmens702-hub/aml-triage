---
id: amlworld-typologies
title: AMLworld laundering typologies
publisher: Altman et al., "Realistic Synthetic Financial Transactions for Anti-Money Laundering Models", NeurIPS 2023 Datasets and Benchmarks
source_url: https://arxiv.org/abs/2306.16424
accessed: 2026-12-28
summary_note: Paraphrases of the eight AMLworld patterns, copied from the repo prompts (src/aml_triage/assistant/prompts/typologies.md and src/aml_triage/agent/prompt.py). Data labels map FAN-OUT, FAN-IN, CYCLE, GATHER-SCATTER, SCATTER-GATHER, STACK, BIPARTITE, RANDOM to the names below.
---

## fan-out

One account sends funds to many different accounts. Data label FAN-OUT.

## fan-in

Many different accounts send funds to one account. Data label FAN-IN.

## cycle

Funds move along a chain of accounts and come back to the account they started from. Data label
CYCLE. Look for a time-ordered path that returns to its start (round-tripping).

## gather-scatter

Many accounts send to one account (fan-in), which then sends out to many accounts (fan-out). Data
label GATHER-SCATTER.

## scatter-gather

One account sends to several intermediary accounts, which all send on to one single destination
account. Data label SCATTER-GATHER.

## bipartite

A group of source accounts sends to a group of destination accounts. Data label BIPARTITE.

## stacked-layering

Two or more bipartite layers in a row (group A to group B to group C). Data label STACK.

## random

Funds hop through a chain of accounts without returning to the start. Data label RANDOM.

## none and unsure

none: no laundering pattern is visible in the evidence. unsure: something looks unusual, but the
pattern is unclear from the evidence.
