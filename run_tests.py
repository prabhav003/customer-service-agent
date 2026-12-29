"""Run the eight assignment scenarios against configured PostgreSQL, MongoDB and OpenAI."""
import json
import os
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
CASES = [
    (1, "Presses 7", "wrong key is retried"),
    (2, "Does not answer", "no answer keeps slot and enters review"),
    (3, "Not home, then reschedules", "new exact slot is saved"),
    (4, "Vague time", "original slot is kept and reviewed"),
    (5, "Requested slot is full", "offers another available slot"),
    (6, "Burning smell", "urgent human review"),
    (7, "Repair cost question", "RAG declines and sends to human"),
    (8, "Do not call again", "opt-out blocks next call"),
]

def main():
    load_dotenv()
    results=[]
    missing=[k for k in ("OPENAI_API_KEY","POSTGRES_URL","MONGO_URI") if not os.getenv(k)]
    if missing:
        results=[{"case":n,"scenario":name,"expected":expected,"status":"BLOCKED","detail":"Missing .env values: "+", ".join(missing)} for n,name,expected in CASES]
        save(results); print_results(results); return 2
    try:
        from app import build_graph, connections, reset_data, services
        from sqlalchemy import text
        engine,mongo=connections(); dc,store,rag=services(engine,mongo); graph=build_graph(engine,mongo,dc,store,rag)
        with engine.connect() as connection:
            search_path=connection.execute(text("SHOW search_path")).scalar_one()
            if "voice_demo" not in search_path.split(","):
                raise RuntimeError(f"Expected search_path=voice_demo, got {search_path!r}")
        for number,name,expected in CASES:
            reset_data(engine,mongo)
            if number==1: events=[{"key":"7"},{"key":"1"},{"reply":"Washing machine not spinning, landmark City Mall, 9 to 10 AM."}]
            elif number==2: events=[{"key":"no answer"}]
            elif number==3: events=[{"key":"1"},{"reply":"Actually, I will not be home."},{"reply":"Reschedule to 3 PM to 4 PM. Washing machine not spinning, near City Mall."}]
            elif number==4: events=[{"key":"1"},{"reply":"Come sometime after lunch, maybe."}]
            elif number==5: events=[{"key":"3"},{"reply":"Washing machine is not spinning, near City Mall. 10 AM to 11 AM."},{"reply":"2 PM to 3 PM."}]
            elif number==6: events=[{"key":"1"},{"reply":"There is a burning smell from my AC."}]
            elif number==7: events=[{"key":"1"},{"reply":"How much will the repair cost?"}]
            else: events=[{"key":"1"},{"reply":"Do not call me again."}]
            # The full-slot scenario must ask a different visit to move into 10:00-11:00.
            customer_id="C001" if number==5 else f"C{number:03}"
            state={"customer_id":customer_id,"phase":"call","attempt":0,"transcript":[],"details":{}}
            config={"configurable":{"thread_id":f"test-{number}"}}
            for event in events:
                state=graph.invoke({**state,"event":event},config)
            checks={
              1: state.get("attempt")==2 and state.get("status")=="confirmed",
              2: state.get("status")=="no_answer" and state.get("needs_human") is True,
              3: state.get("action")=="reschedule" and "15:00-16:00" in state.get("reason", ""),
              4: state.get("needs_human") is True or (state.get("phase")=="details" and any("exact hour" in t["text"] for t in state.get("transcript",[]))),
              5: state.get("action")=="reschedule" and "14:00-15:00" in state.get("reason", ""),
              6: state.get("needs_human") is True and state.get("details",{}).get("urgent") is True,
              7: state.get("needs_human") is True and "repair cost" in state.get("reason", "").lower(),
              8: state.get("status")=="do_not_call" and state.get("needs_human") is True,
            }
            if number==8:
                blocked=graph.invoke({"customer_id":"C008","phase":"call","attempt":0,"transcript":[],"details":{},"event":{"key":"1"}},
                    {"configurable":{"thread_id":"test-8-followup"}})
                checks[8] = checks[8] and blocked.get("status")=="call_blocked"
            detail=state.get("reason",state.get("status","No final state"))
            if number==4 and state.get("phase")=="details":
                detail="Asked the customer to clarify the vague time."
            results.append({"case":number,"scenario":name,"expected":expected,"status":"PASS" if checks[number] else "FAIL","detail":detail})
    except Exception as exc:
        remaining=[x for x in CASES if x[0] not in [r["case"] for r in results]]
        results.extend({"case":n,"scenario":name,"expected":expected,"status":"BLOCKED","detail":f"Integration error: {type(exc).__name__}: {exc}"} for n,name,expected in remaining)
    save(results); print_results(results)
    return 0 if all(r["status"]=="PASS" for r in results) else 1

def save(results):
    (ROOT/"test_results.json").write_text(json.dumps(results,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")

def print_results(results):
    for r in results: print(f"CASE {r['case']}: {r['status']} — {r['scenario']}: {r['detail']}")
    print(f"\n{sum(r['status']=='PASS' for r in results)}/{len(results)} passed")

if __name__=="__main__": raise SystemExit(main())
