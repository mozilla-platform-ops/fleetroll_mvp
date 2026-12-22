# Worker identity ownership and gwhc

Decision for mvp-hgub and mvp-c1g4: gwhc should eventually own Linux worker
launch recognition and publish a separately versioned identity evidence object.
Fleetroll remains responsible for gathering, freshness, configured intent,
Taskcluster lookup, and comparison. The immediate Fleetroll compatibility fix
supports the prototype launch while the upstream contract is absent; it is not a
reason to infer identity from a healthy process or override alone.

## Proposed producer contract

Add an optional, explicitly versioned identity object to the upstream JSON
report after agreeing and implementing the producer contract. It must include:

- Collection status and reason; a complete provisioner, worker type, group,
  and worker ID only on successful validation.
- Source kind distinguishing an active worker process and its effective config
  from a managed launcher/config fallback when no worker is running. Include
  enough non-secret provenance to explain the selected process and config path.
- A report timestamp and evidence of ambiguous, unreadable, missing, unsupported,
  and unverified selection. Conflicting active identities must not be resolved
  by arbitrarily choosing one. Never emit credentials or complete config files.
- A documented relationship between process identity, config selection and
  observation time, including races and whether executable arguments are
  authoritative. Configured identity does not prove registration or health.

The existing upstream schema v1 does not provide this object: its Puppet check
may report worker type, but that does not establish a full running identity.
Do not reinterpret that field as one. Specify additive compatibility or bump
the upstream schema as appropriate when the producer is implemented, and test
both old and new producer/consumer combinations. Fleetroll must recognize only
documented versions, preserve raw evidence and return unknown on malformed or
unsupported identity data.

## Consumer migration

On Linux, prefer valid, fresh, source-qualified gwhc identity once the producer
contract exists. Preserve source, status, timestamp and selection kind. During
migration retain Fleetroll's collector as a separately labeled fallback for old
or unavailable gwhc; do not silently resolve contradictory contemporaneous
identities. Define precedence and disagreement behavior in tests before enabling
the fallback. An explicit failed or ambiguous current observation must not be
turned into an apparently current identity by a stale result or override.

Fleetroll still compares configured intent with observed identity and queries TC
by the complete identity; successful TC evidence is independent. Stopped-worker
fallbacks must be labeled as configuration rather than running-process evidence.
macOS and Windows continue to use their own supported collection paths. No
recovery or deployment authority follows from these observations.

## Delivery

Follow-up bead `mvp-g8ck` tracks implementation. Implement and test the producer
in ronin_puppet, including prototype and normal
launches, stopped workers, conflicts and credential exclusion. Then add the
consumer and migration tests in Fleetroll, validate live normal and prototype
hosts, and retire duplicate Linux launch parsing only after supported deployed
versions and missing-gwhc behavior are understood. This document is a decision
and proposed contract, not a claim that gwhc already implements it.
