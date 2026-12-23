# Messaging (Zaqar-like)

Message queues of a project, for its applications. Producers post, consumers claim messages, process them and then delete (ack) them. A message that is not deleted before its claim ends shows up again, so every message is delivered at least once and may be delivered twice.

## Architecture

- `messaging-api` (controller, port 8022, `User=cloudx`), tables `msg_queues` and `msg_messages` in PostgreSQL. No worker and no new credentials.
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

## Limits

| What | Limit | Answer |
|---|---|---|
| Queues of a project | quota `max_queues`, 100 | 413 |
| All message bodies of a project | quota `max_message_mb` (MiB), 1024 | 413 |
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
```

Deleting a message that is claimed must include the matching `claim_id` (409 otherwise). The `reader` role can only read. Every route has a policy action, `messaging:*` in [policy.md](policy.md).

## Configuration

`messaging_api_url` in `cloudx.conf`. Dashboard: the Queues page (Compute).

## What it does not do

No topics, subscriptions, push notifications or message encryption. Messages are stored in the controller's PostgreSQL, so this is not a high-throughput broker. The dashboard only creates queues, shows counts and deletes them; the rest goes through the API or CLI.
