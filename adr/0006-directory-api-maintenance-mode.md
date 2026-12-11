# ADR 6 - Directory API maintenance mode

Status: Accepted  
Date: 2026-12-07

## Context

Rolling out larger directory releases that contain fundamental changes
to the database structure and/or API logic becomes increasingly risky
both due to the sheer size but also complexity of the infrastructure
and applications we manage.

We take great care in simplifying the directory over time and covering 
all cases we can think of in automated tests, but growing complexity
dictates that combinatorial issues will lurk *somewhere*.

To help us raise confidence in releasing larger changes we need better
tooling to measure and predict the impact based on real data.

## Decision

We introduce a "global API maintenance mode" that will suppress API access for
all clients. This will initially affect the machine API, the customer API,
and the asynchronous job queue.

Synchronous APIs are expected to inform their clients about the ongoing
maintenance using appropriate responses, e.g. "HTTP 503 In maintenance".

A list of "API maintenance exceptions" will allow operators to progressively
allow traffic to the different APIs based on discriminators like the API
type, the clients parameters (e.g. name, resource group, location), the queue
job types, and potentially others in the future.

A preview mode for the various APIs assists investigating whether API results
are correct. We only allow this for read-only requests at the time - even
though we could rely on transaction rollback, we might still be triggering
side effects.

The job queue quarantines new jobs while the API maintenance is active and the
admin UI allows inspecting them and then delete or process them manually.

Individual queue job implementations (e.g. Consul KV store exports) can
provide additional preview data to assist with the inspections.

## Consequences

When rolling out major changes we can now enable maintenance mode, either manually
up front or through an Alembic migration.

Clients may cause noise and may need to be updated to handle the maintenance mode in a graceful fashion.

When introducing major new APIs in the future we need to ensure a choke-point for the maintenance mode exists.

When introducing new functions in APIs we need to provide sufficient preview mode support to help operators make good decisions about the API consistency and disabling maintenance.
