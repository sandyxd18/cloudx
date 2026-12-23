# Messaging (Zaqar-like)

Message queues and topics of a project, for its applications. A queue: producers post, consumers claim messages, process them and then delete (ack) them. A topic: what is published goes to all its subscriptions, queues and webhooks. A message that is not deleted before its claim ends shows up again, so every message is delivered at least once and may be delivered twice.

## Architecture

- `messaging-api` (controller, port 8022, `User=cloudx`), tables `msg_queues`, `msg_messages`, `msg_topics`, `msg_subscriptions` and `msg_deliveries` in PostgreSQL. No worker and no new credentials: threads of the API send to webhooks and clean up.
- Claims use `SELECT ... FOR UPDATE SKIP LOCKED`, so parallel consumers never get the same message and do not wait for each other, also with several controllers.
- FIFO order per queue (ascending id). No strict guarantee between parallel claims.
- Expired messages are never returned. A thread of the API removes them every minute (`MESSAGING_SWEEP_INTERVAL` seconds, 0 turns it off); with several controllers one of them works at a time.

## Queues

```
cloudx queue create failed --ttl 1209600
cloudx queue create jobs --ttl 7200 --dead-letter failed --max-claims 5 --metadata team=video
cloudx queue set jobs --delay 10
cloudx queue show | stats | delete jobs
cloudx queue purge jobs                  # delete all messages, keep the queue
```

| Setting | API field | Values | Default |
|---|---|---|---|
| `--ttl` | `default_ttl` | 60 seconds to 14 days: how long a message is kept when it does not say so itself | 3600 |
| `--delay` | `default_delay` | 0 to 900 seconds: how long a new message is hidden; shorter than the ttl | 0 |
| `--max-bytes` | `max_message_bytes` | 1 to 65536: largest message body, as JSON | 65536 |
| `--dead-letter`, `--max-claims` | `dead_letter_queue`, `max_claims` | a queue of the same project, and 1 to 100; always both | none |
| `--description`, `--metadata` | `description`, `metadata` | up to 255 characters; up to 50 pairs of text | empty |

A change of `default_ttl` or `default_delay` applies to messages posted afterwards.

A queue is named by its name in your project, or by its id. An admin reaches the queues of other projects by id, a domain admin those of the domain.

## Messages and claims

```
cloudx queue post jobs '{"task": "resize", "id": 7}' --ttl 600 --delay 30
cloudx queue claim jobs --ttl 60 --limit 5
cloudx queue claim-renew jobs <claim_id> --ttl 300      # the work takes longer
cloudx queue ack jobs <message_id> <message_id> --claim <claim_id>
cloudx queue claim-release jobs <claim_id>              # give up, the messages are free at once
cloudx queue pop jobs                                   # take and delete in one step
cloudx queue peek jobs --limit 50 --marker <message_id>
cloudx queue message jobs <message_id>
```

- `ttl` counts from the moment of posting, also for a delayed message.
- A claimed message is not removed before its claim ends, even when its `ttl` is over. After that its `ttl` counts again: when it is over, the message does not come back.
- A claim that has ended cannot be renewed or released (404), and an ack with its id answers 409 when somebody else has the message by then.
- `pop` is for messages that may get lost: when the consumer fails after it, the message is gone.

## Dead-letter queues

A message that keeps failing would come back until its `ttl` is over. With `dead_letter_queue` and `max_claims`, a message that was claimed `max_claims` times without an ack moves to the other queue when that last claim has ended: at the next claim or `pop`, or within a minute. There it starts anew with the default ttl of that queue (give it a long one), and `origin` tells the queue, message id, number of deliveries and time of posting it had.

The dead-letter queue cannot have one itself, and cannot be deleted while a queue uses it (409). When it is full, messages wait in their queue and are not handed out.

## Topics

```
cloudx topic create orders
cloudx topic subscribe orders --queue billing
cloudx topic subscribe orders --queue mail --ttl 86400            # ends after a day
cloudx topic subscribe orders --url https://example.org/hook --dead-letter failed
cloudx topic publish orders '{"order": 7}'
cloudx topic subscriptions orders
cloudx topic subscription-set orders <subscription_id> --no-ttl
cloudx topic deliveries orders <subscription_id> --state failed
cloudx topic unsubscribe orders <subscription_id>
```

A topic holds no messages. Publishing copies each message to every subscription there is at that moment; without subscriptions it goes nowhere.

**Queues.** The queue must be in the project of the topic. All subscribed queues get the message in one transaction, with their own default ttl and delay. When one of them is full or takes no messages of that size, nothing is published and the answer names the queue (429 or 413). `origin` of the message tells the topic, the message id and the time of publishing. A queue cannot be deleted while a subscription uses it (409).

**Webhooks.** Each message is sent on its own, a moment after publishing:

```
POST /hook HTTP/1.1
Content-Type: application/json
X-CloudX-Message-Id: 0b4c...
X-CloudX-Timestamp: 1798000000
X-CloudX-Signature: sha256=5f1e...

{"id": "0b4c...", "topic": "orders", "subscription_id": "...", "published_at": "2026-12-23T01:02:03.000004Z", "body": {"order": 7}}
```

- The signature is the HMAC-SHA256 of the timestamp, a dot and the body as it was received, with the secret of the subscription. The secret is shown once, when the subscription is made (`--secret` sets one of your own; `subscription-set --secret` replaces it, also for messages that already wait). Check the signature before parsing, and refuse old timestamps:

  ```python
  expected = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
  ok = hmac.compare_digest(signature, "sha256=" + expected) and abs(time.time() - int(timestamp)) < 300
  ```
- Any 2xx within 20 seconds means that it arrived. Everything else is tried again after 10 seconds, 1 minute, 5 minutes and 30 minutes: five attempts in about 36 minutes. A redirect counts as a failure; subscribe the final URL.
- After that it goes to the dead-letter queue of the subscription, if it has one. `origin` tells the URL and the last error.
- A message arrives at least once and may arrive twice, for example when a controller goes down while it waits for the answer. The message id stays the same. The order is not kept.
- At most 2 requests at the same time go to one subscription, and 8 to all of a project.
- `topic deliveries` shows what came of them: those that wait, the last 100 that arrived and the last 1000 that failed, for at most 7 days.
- The URL must lead to a public address. This is checked at every attempt, and the request goes to the address that was checked. The operator can allow networks, such as the one of the floating IPs, with `outbound_allowed_networks` in `cloudx.conf`. That opens them for every user, and also for event webhooks and image imports, so never list a network where the controllers are.

## Limits

| What | Limit | Answer |
|---|---|---|
| Queues and topics of a project, together | quota `max_queues`, 100 | 413 |
| All message bodies of a project, in queues (each copy counts) and waiting for webhooks | quota `max_message_mb` (MiB), 1024 | 413 |
| Subscriptions of a topic | 100 | 413 |
| Messages that wait for one webhook | 10,000 | published, but they fail there at once and go to its dead-letter queue |
| Messages in a queue | 10,000 | 429 |
| Claim | 30 seconds to 12 hours (default 5 minutes), 20 messages | 422 for the time; more than 20 gives 20 |
| `POST` of messages | 10 at once, 100 levels of nesting, no `NaN` or `Infinity` | 422 |

An admin changes the quotas with `cloudx auth project quota set <project> max_queues=20 max_message_mb=100`; a domain can have a limit for all its projects together. A change takes up to 10 seconds. Nothing is deleted when a limit is set below what is there. `cloudx queue usage` shows what the project uses. Expired messages count until they are removed.

## API

```
PUT    /queues/{queue}                       {"default_ttl":..., ...}   (body optional)
GET    /queues        GET /usage             GET /queues/{queue}        GET /queues/{queue}/stats
PATCH  /queues/{queue}                       only the settings that change; dead_letter_queue null turns it off
DELETE /queues/{queue}
POST   /queues/{queue}/messages              {"messages":[{"body":..., "ttl":3600, "delay":0}]}
GET    /queues/{queue}/messages?limit=&marker=        (look without claiming; "next" is the next marker)
GET    /queues/{queue}/messages/{id}
DELETE /queues/{queue}/messages/{id}?claim_id=        (ack)
DELETE /queues/{queue}/messages?ids=1,2,3&claim_id=   -> {"deleted", "claimed", "not_found"}
POST   /queues/{queue}/pop?limit=            POST /queues/{queue}/purge
POST   /queues/{queue}/claims?ttl=&limit=    -> {"claim_id", "items"}
GET    /queues/{queue}/claims/{claim_id}     PATCH ...?ttl=   (renew, from now)     DELETE (release)

PUT    /topics/{topic}                       {"description":..., "metadata":{...}}   (body optional)
GET    /topics        GET /topics/{topic}    PATCH /topics/{topic}      DELETE /topics/{topic}   (with its subscriptions)
POST   /topics/{topic}/messages              {"messages":[{"body":...}]}    -> {"ids", "subscriptions"}
POST   /topics/{topic}/subscriptions         {"queue":...} or {"url":..., "secret":..., "dead_letter_queue":...}, both with "ttl"
GET    /topics/{topic}/subscriptions
GET    /topics/{topic}/subscriptions/{id}    PATCH {"ttl":..., "secret":..., "dead_letter_queue":...}    DELETE
GET    /topics/{topic}/subscriptions/{id}/deliveries?state=&limit=&marker=   (the newest first)
```

A topic is named like a queue: by name in your project, or by id.

Deleting a message that is claimed must include the matching `claim_id` (409 otherwise). The `reader` role can only read. Every route has a policy action, `messaging:*` in [policy.md](policy.md).

## Configuration

`messaging_api_url` and `outbound_allowed_networks` in `cloudx.conf`. Dashboard: the Queues and Topics pages (Compute).

## What it does not do

No filters on subscriptions, no mail or mobile push, no confirmation by the endpoint before a webhook gets messages. Messages and the secrets of webhooks are not encrypted in the database. Messages are stored in the controller's PostgreSQL, so this is not a high-throughput broker. The dashboard does not claim messages, change subscriptions or edit metadata; that goes through the API or CLI.
