# Integration design (one page)

```mermaid
flowchart LR
  B[Booking platform] -->|booking webhook| A[Agent API / Streamlit demo]
  A --> Q[Call queue]
  Q --> G[LangGraph worker]
  G <-->|keypress and transcript| T[Telephony provider]
  G --> P[(PostgreSQL)]
  G --> M[(MongoDB)]
  G -->|schedule update| B
  G --> H[Human review queue]
  H -->|resolve| A
```

**APIs:** `GET /visits?date=` · `PATCH /visits/{id}` · `POST /calls` · `POST /reviews/{id}/resolve`.
**Webhooks:** booking created/changed (in), call keypress/speech/status (in), schedule finalised (out).

PostgreSQL holds customers, technicians, visits, waiting list, call responses and final schedule because these records have relationships and need transactions. `UNIQUE (technician_id, visit_date, slot)` is the last guard against double booking. MongoDB holds complete transcript documents, extracted JSON and decision logs because each call may have a different set of conversational fields and is read as a document.

| Failure | Handling |
|---|---|
| No answer or busy | Keep the slot and add a human review item |
| Duplicate booking webhook | Ignore event IDs already recorded in a production `webhook_events` table |
| Model timeout or invalid output | Retry, then route to human review |
| Two workers request a slot | PostgreSQL unique constraint rejects the second write |
| Booking platform is down | Persist an outbox update and retry with increasing delays |
| Worker crashes | Resume a PostgreSQL-backed LangGraph checkpoint |

The demo is text only, uses an in-memory LangGraph checkpointer and a Streamlit review screen. A production service would add a queue, idempotent webhook table and outbox.




| Box | In simple words |
|---|---|
| Booking platform | Where customers book a repair |
| Agent API | The door where information enters your system |
| Call queue | The line of customers waiting for a call |
| LangGraph worker | The brain that runs your agents |
| Telephony provider | The service that makes the phone call |
| PostgreSQL | Stores lists, such as customers and the schedule |
| MongoDB | Stores conversations and decisions |
| Human review queue | Cases a person needs to check |

**How it works**

1. A customer books a repair.
2. The booking platform tells your system about it.
3. Your system puts the customer in the call line.
4. The brain calls the customer through the phone service.
5. The customer presses a key or speaks.
6. Your system saves what happened.
7. If there's a problem, such as a burning smell, a person checks it.
8. Your system sends the new schedule back to the booking platform.

