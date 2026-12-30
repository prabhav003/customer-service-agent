# Shramii repair visit simulator

Streamlit text simulation for tomorrow's repair confirmations. There are no phone calls. Each keypress and each Hindi or English reply is entered by the user, and the LangGraph resumes after every turn. 

## Setup and run

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m streamlit run app.py
```

Fill the six values in `.env` first. `POSTGRES_URL` can use `postgresql+psycopg://...`; this project uses psycopg 3. PostgreSQL and MongoDB must be reachable. PostgreSQL app data lives only in the `voice_demo` schema, with `search_path=voice_demo` set on every app connection. **Reset mock data** rebuilds the app tables inside `voice_demo` and reseeds 10 visits, 3 technicians and 4 waiting-list customers; it does not change tables in `public` or another schema.

The `.env` contains exactly:

```dotenv
OPENAI_API_KEY=
POSTGRES_URL=
MONGO_URI=
LANGSMITH_TRACING=
LANGSMITH_API_KEY=
LANGSMITH_PROJECT=
LANGSMITH_ENDPOINT=
```

LangChain uses `gpt-4o-mini` structured output for Hindi/English extraction. RAG embeds only the short FAQ and service price list. There are no repair prices: a repair cost question is unanswered and goes to the review queue. Set `LANGSMITH_TRACING=true` and provide a valid account to capture runs and create shareable trace links.

## What the app does

- Press 1 to confirm, 2 to request cancellation, 3 to reschedule, enter a wrong key, or select no answer. A wrong key gets one retry.
- For cancel, it asks for yes/no first. Unclear answers keep the original visit and create a review item.
- It collects the appliance problem, landmark and time. It displays the extracted JSON and decision reason.
- It shows tomorrow's schedule grouped by technician and a human review queue with a resolve action.
- It tells the customer the new time when a visit moves. A full slot gets an offer of free alternatives.
- Any technician can take any visit. PostgreSQL enforces `UNIQUE (technician_id, visit_date, slot)`.

## Database use

PostgreSQL stores customers, technicians, visits, waiting list, call responses, final schedule and human review items. These related records need foreign keys, transactions and the double-booking constraint. MongoDB stores each complete conversation, extracted detail JSON and decision log as documents, which suits variable conversation content and document-shaped review.

The PostgreSQL schema is in [`schema.sql`](schema.sql) and is also defined in `app.py` (`SCHEMA`). Schedule query, scoped to the app schema:

```sql
SELECT t.name AS technician, s.slot, c.name AS customer, s.status, s.reason
FROM voice_demo.final_schedule s
JOIN voice_demo.technicians t USING (technician_id)
JOIN voice_demo.customers c USING (customer_id)
WHERE s.visit_date = CURRENT_DATE + 1
ORDER BY t.name, s.slot;
```

MongoDB saved conversation:

```javascript
db.transcripts.findOne({ customer_id: "C006" }, { _id: 0 })
```

MongoDB human review query:

```javascript
db.decision_logs.find(
  { needs_human: true },
  { _id: 0, customer_id: 1, reason: 1 }
)
```

## Assignment artifacts

- `integration_design.md`: flow diagram, APIs, webhooks, database boundaries and failure handling.
- `detail_agent_examples.jsonl`: ten Hindi and English input/output examples.
- `run_tests.py`: runs all eight scenarios against configured services and writes `test_results.json`.
- `trace_links.md`: where to record successful and failed LangSmith run links after credentials are supplied.
- `demo_script.md`: a timed three-minute screen-recording walkthrough.

Run the cases with:

```bash
python run_tests.py
```

The test runner uses real PostgreSQL, MongoDB and OpenAI services, so missing credentials or unreachable services are reported as `BLOCKED` rather than counted as passes. 


## Flow

Booking/customer selection → keypress → detail extraction → FAQ/price RAG when asked → decision → schedule update or human review. The graph's current call state is checkpointed in memory for the text simulation. Production deployment should use a durable PostgreSQL checkpointer, queue, idempotent webhook table and outbox; those integration notes are in `integration_design.md`.
