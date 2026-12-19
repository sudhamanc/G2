# ADR-0028: Email delivery via a configured transport abstraction (SES or capture simulator) with bounded in-invocation retries

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory: add-notification-service, HLD stage)
- **Change:** add-notification-service

## Context

The notification spec requires: email delivered "through the configured email
transport", the outcome recorded per notification, a failing send retried a
**bounded** number of times, then marked delivery-failed, listed for operations
and eligible for authorized resend — "never retried forever". A delivery
failure MUST NOT prevent the in-app notification from existing. Tests and the
demo must assert sent email content **without a real mail system** (proposal:
an email-capture transport in the simulator set).

Platform constraints (AGENTS.md §5/§7, §2.4): fully serverless, no VPC (so no
SMTP relay host), cost-minimal, and **retry ownership is layered** — durable
step retries for external-system calls, SQS redrive for *event delivery*,
fallout tasks when retries are exhausted; never retry in two layers at once.
Email sending is a short, fire-and-forget side effect, not a durable workflow
step, and the consumer's SQS redrive layer already owns hub-event delivery
reliability — adding another queue/retry layer for email would double-retry.

## Decision

1. **A small `EmailTransport` abstraction with two built-in implementations,
   selected by stack configuration (SSM/env), not by rule data:**
   - `ses` — Amazon SES v2 `SendEmail` through the consumer Lambda's execution
     role (no API keys, no Secrets Manager entry; us-east-2 supported, free
     identity verification, ~$0.10 per 1,000 messages, **no hourly charge**);
   - `capture` — an HTTPS POST to the **email-capture simulator** endpoint,
     which records `{to, subject, body}` for tests and demos and can be
     scripted to fail (the retry-demo scenario). This is the default for dev
     and demo.
   The transport URL/selection is fixed stack configuration, never
   user-editable through the rules API — so there is no SSRF surface (§8.6).
2. **Ordering: in-app first, email second.** The DSQL transaction commits the
   in-app notification(s) and outbox rows; only after commit does the handler
   attempt email sends. A transport failure can therefore never prevent the
   in-app notification from existing (spec requirement).
3. **Bounded retries are in-invocation:** up to 3 attempts with short backoff
   inside the same consumer invocation, then the delivery attempt row is marked
   `failed` with the last error reason and **no further automatic attempts
   occur**. Recovery is the authorized, audited operations **resend** action
   (records operator and time). Showcase volumes make in-invocation retries
   cheap; the propagation bound (p95 ≤ 30 s) is met because the in-app
   notification is already committed and announced before sending starts.
4. **Per-recipient send:** each email recipient gets their own send with their
   own delivery-attempt records; one failing address does not affect others. A
   recipient without an email address on file simply gets in-app only — no send
   is attempted and that is not a failure.

## Consequences

- No new queue, no new retry layer: email reliability semantics are exactly
  "bounded attempts, then visible failure + human resend", which the spec
  asks for and which keeps §2.4's layering clean.
- The demo can show the whole email story (sent → capture inbox; forced
  failure → retries exhausted → failed list → resend) by flipping the
  capture simulator's scenario — configuration, not code.
- Switching from capture to SES (or back) is a configuration change with no
  deploy of business logic; SES requires only a verified sender identity.
- Risk accepted: a consumer invocation that dies mid-email (after commit,
  before the attempt row is written) leaves the notification without a
  delivery record; the operations failed/undelivered view and resend cover it,
  and the alternative (a durable per-email execution) is disproportionate.

## Alternatives considered

- **SES only.** Rejected: tests and demos would need a real mailbox or heavy
  mocking, and the spec explicitly wants a capture mechanism; SES-only also
  removes the config-driven demo moment.
- **A dedicated email SQS queue with DLQ marking failures.** Rejected: it
  stacks a second automatic-retry layer on top of the consumer's own SQS
  redrive (§2.4 forbids retrying in two layers), delays the failed-state
  outcome, and adds infrastructure for a send that takes milliseconds.
- **Third-party email API (SendGrid/Postmark etc.).** Rejected: an external
  paid dependency outside AWS for a showcase; SES is the platform-native,
  cost-free-when-idle choice.
- **Durable execution per email send.** Rejected: sending is short and
  non-waiting; durable executions are for waits and sagas, not side effects
  this small.