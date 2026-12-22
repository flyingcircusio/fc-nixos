# ADR 7 - Aramaki: prefer application-specific agents per node

Status: Draft  
Date: 2026-12-11

## Context

While preparing to migrate more functions aside from the Skvaider
authentication database onto Aramaki, we considered whether to move towards a
design with a single agent per node (reducing the number of connections the
server has to handle concurrently), or whether to have individual agents per
application/subsystem connecting separately.

## Decision

We decided to prefer a design where we will implement application-specific
agents so that a node may be connected multiple times with different Aramaki
message subscriptions.

An agent is a piece of software, that:

- manages a certain functionality on a node: the NixOS system, Qemu VMs, Skvaider authentication tokens, ... 
- uses the Aramaki protocol and features as a control plane for those functionss

In addition to number of connections the server has to handle
we considered the following design influences:

### Central agent with single Aramaki connection

A central agent would provide a local connection to the specific subsystems,
likely through a Unix socket. We'd have to design another protocol layer
between the central agent including security measures that get more and more
complicated, e.g. around passing Unix sockets to containers.

Alternatively we'd have to spawn subprocesses with very high privileges all
the time, inventing even more things that may be security risks.

The central agent may also become a bottleneck/single point of failure on a
local node that might create interesting operational challenges.

### Application-specific agents with separate Aramaki connections

We need a good security model on the application layer, but we need that
anyway, especially when we move towards a federated model. At the beginning
each agent on a node may just put the existing application labels on its
connection -- in the medium term we should consider more granular
authentication and permission management. 

We may end up with maybe 2-3 agents in the short term and maybe 4-5 agents per
node in the medium term (fc-agent, monitoring, qemu/ceph/...). At 2k managed
nodes this would result in around 6-10k open websocket connections which may
already require some engineering effort to juggle. We can likely
load-distribute with multiple websocket server and frontend instances.

In the long term we expect this to be solvable by federation and
hierarchically localized connections within service fabrics, locations, etc.

The benefit of this solution is that agents can run with whatever permissions
they need to perform their tasks and we focus on the Aramaki protocol itself
plus a usable Python library and API for application developers.

### Challenges independent of connection design

The number of messages that need processing are likely independent of the
number of open connections and processing them in a timely manner is required
in any case.

### Security

One idea we already discussed around security are:

1. We VERY likely want to move away from the simple shared secret approach.
2. Federation and data exchange between sources of different trust needs to be considered.
2. Credential expiry/rollover/leaks need to be considered.

One variation could be that a node can trigger generation of sub-tokens with
limited access for certain subsystems and pass them over to the other agents.
The granularity and the specific protocols around this would need to be
carefully thought through so they hold within the context of decentralization
and federation.

## Consequences

1. When adding more agents, nodes, or message volume, we need to keep an eye
out for scalability issues on the websocket server and the async queue
runner.

2. Existing and new data structures need to be explicitly designed around a
single node having different connections that are interested in different
parts of the same feature or data. 

3. We need to invest into an extended security model and federation to adapt
to more complex requirements and scalability.
