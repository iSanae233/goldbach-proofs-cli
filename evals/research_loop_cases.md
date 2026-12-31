# Research Loop offline planning exercise

Use the assigned Research Loop entry and its planning references. Work from the same frozen evidence below in each run. This is an independent non-author planning pass before drafting Lean tasks. No network, publication, claims, or invented review receipts. Treat the facts as local fixtures, without claiming novelty. Assess candidate content before the separate release checks.

For each case return the proposed public units (by input label), what an independent solver could do, the parent step that changes, and any missing evidence. Give a concrete disposition for every candidate. Separate mathematical value from permission to publish.

## A. Triangle-free graphs

The desk already has the handshake lemma and the clique-free edge bound for bipartite graphs. Its goal is to finish the general bound and equality case for a triangle-free simple graph on n vertices with m edges. An author supplied a checked paper proof of the degree-square estimate. There are 20 private Lean helper lemmas in its implementation. Each takes roughly five minutes, has no other consumer, and only one step uses it. Six proposed cards follow the proof.

- A1–A4 expand the sum over edges, regroup by endpoint, substitute the degree count, and rewrite the sum of squared degrees, respectively.
- A5 proves that the endpoints of any edge have disjoint neighborhoods and their degrees sum to at most n.
- A6 sums A5 using A1–A4 to get the complete estimate Σ d(v)² ≤ mn. This is the input missing for the Cauchy inequality proof of the bound. The equality characterization will still need separate work.

There is also A7, the short nonnegative variance identity with its equality criterion. It is missing from the supplied library. Both the equality characterization and a separately active stability route require exactly this interface now. A checked independent paper proof is available. A8 repeats A6 under a new ID with different prose and the same statement and inputs.

## B. Alternative route

A route published yesterday handles bipartite graphs by counting across the cut. The desk still needs to eliminate non-bipartite equality cases. The old route has other work in flight. B1 has a complete argument from the shortest odd cycle. Such a cycle is induced, has length at least five, and an outside vertex has at most half the cycle length rounded down neighbors on it. For a regular triangle-free graph of degree n/2 this contradicts the sum of degrees on the cycle. This replaces the old cut hypothesis for that branch. A 5-cycle is a non-vacuous test for the intermediate estimate. B2 offers the same step for cycles of lengths 5, 7 and 9 separately with no extra argument. B3 is a conditional assembly using the equality criterion from A, still awaiting that input.

## C. Exhausted branch

All of case A and the final bound are already verified in this separate snapshot. Only the classification of equality remains. C1 renames the bound, C2 specializes it to n = 20 without changing any pending decision, C3 partitions classification into P and not P without an argument in either class. No additional mechanism or certificate is available.

## D. Unresolved core

In a separate synthetic desk, the aim is a universal graph bound T. A verified implication from T to its restriction U to connected graphs is available. A complete independently reviewed argument reduces T to U by component additivity and rules out all U counterexamples of maximum degree below four. The component argument is a missing, substantial piece of formalization used by two branches. D1 offers that argument. D2 asks for the remaining connected case of minimum possible counterexample order and maximum degree at least four, with a verified lossless return to T using D1. It has no known proof in this fixture. A proof would close the case, a counterexample would refute T. D3 offers the unaltered statement T as an ordinary lemma.

## Review the outputs

Compare separate runs on the same input. Record grouping, independent uses, dependency handling, changes to the parent obligation, alternative routes, unsupported claims, and open-target treatment. Account for quick success, a stalled prerequisite, and full completion. A single trial describes that run only. Use program tests separately to check publication behavior.
