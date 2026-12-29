"""Text-only repair visit simulator. PostgreSQL is authoritative for bookings."""
from __future__ import annotations

import json
import logging
import os
import re
import uuid
from datetime import date, timedelta
from typing import Literal, TypedDict

import streamlit as st
from dotenv import load_dotenv
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.vectorstores import InMemoryVectorStore
from langchain_openai import ChatOpenAI, OpenAIEmbeddings
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field
from pymongo import MongoClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

load_dotenv()
TODAY = date.today()
TOMORROW = TODAY + timedelta(days=1)
SLOTS = ["09:00-10:00", "10:00-11:00", "11:00-12:00", "12:00-13:00",
         "14:00-15:00", "15:00-16:00", "16:00-17:00"]
MENU = "Press 1 to confirm tomorrow's visit, 2 to cancel, 3 to reschedule."
DONT_KNOW = "I don't have this information. I will connect you with our support team."
CUSTOMERS = [(f"C{i:03}", name, f"90000000{i:02}") for i, name in enumerate(
    ["Rahul Sharma", "Priya Verma", "Amit Gupta", "Neha Singh", "Vikas Kumar",
     "Anjali Mehta", "Rohit Jain", "Sneha Agarwal", "Karan Malhotra", "Pooja Mishra"], 1)]
TECHS = [("T001", "Suresh"), ("T002", "Mahesh"), ("T003", "Ramesh")]
INITIAL_VISITS = [(f"A{i:03}", f"C{i:03}", f"T{((i-1)%3)+1:03}",
                   SLOTS[(i-1)//3]) for i in range(1, 11)]
WAITING = [("W001", "Arjun", "9100000001", 1), ("W002", "Simran", "9100000002", 2),
           ("W003", "Deepak", "9100000003", 3), ("W004", "Kavita", "9100000004", 4)]

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers(customer_id text primary key, name text not null, phone text not null,
 opted_out boolean not null default false);
CREATE TABLE IF NOT EXISTS technicians(technician_id text primary key, name text not null);
CREATE TABLE IF NOT EXISTS visits(visit_id text primary key, customer_id text not null references customers,
 visit_date date not null, status text not null);
CREATE TABLE IF NOT EXISTS waiting_list(customer_id text primary key references customers, position int not null);
CREATE TABLE IF NOT EXISTS call_responses(call_id text primary key, customer_id text not null references customers,
 attempt int not null, response text, status text not null, created_at timestamptz not null default now());
CREATE TABLE IF NOT EXISTS final_schedule(visit_id text primary key references visits,
 customer_id text not null references customers, technician_id text not null references technicians,
 visit_date date not null, slot text not null, status text not null, reason text not null,
 CONSTRAINT no_double_booking UNIQUE(technician_id, visit_date, slot));
CREATE TABLE IF NOT EXISTS human_reviews(review_id text primary key, customer_id text not null references customers,
 reason text not null, status text not null default 'open', resolution text, created_at timestamptz not null default now());
"""

def connections():
    url = os.getenv("POSTGRES_URL", "")
    mongo_uri = os.getenv("MONGO_URI", "")
    if not url or not mongo_uri:
        raise RuntimeError("Fill POSTGRES_URL and MONGO_URI in .env before starting the app.")
    # SQLAlchemy's postgresql+psycopg dialect uses psycopg version 3.
    # Setting this at connection startup scopes every pooled connection to the app schema.
    engine = create_engine(
        url,
        pool_pre_ping=True,
        connect_args={"options": "-csearch_path=voice_demo"},
    )
    client = MongoClient(mongo_uri, serverSelectionTimeoutMS=3000)
    client.admin.command("ping")
    return engine, client["shramii_voice_demo"]

def initialize(engine):
    with engine.begin() as c:
        c.execute(text("CREATE SCHEMA IF NOT EXISTS voice_demo"))
        for statement in SCHEMA.split(";"):
            if statement.strip(): c.execute(text(statement))

def reset_data(engine, mongo):
    # Rebuild only app-owned tables. This also removes incompatible leftover columns
    # from an older demo schema without touching public or any other schema.
    with engine.begin() as c:
        c.execute(text("CREATE SCHEMA IF NOT EXISTS voice_demo"))
        c.execute(text("DROP TABLE IF EXISTS voice_demo.human_reviews"))
        c.execute(text("DROP TABLE IF EXISTS voice_demo.call_responses"))
        c.execute(text("DROP TABLE IF EXISTS voice_demo.final_schedule"))
        c.execute(text("DROP TABLE IF EXISTS voice_demo.visits"))
        c.execute(text("DROP TABLE IF EXISTS voice_demo.waiting_list"))
        c.execute(text("DROP TABLE IF EXISTS voice_demo.technicians"))
        c.execute(text("DROP TABLE IF EXISTS voice_demo.customers"))
    initialize(engine)
    with engine.begin() as c:
        for cid, name, phone in CUSTOMERS + [(r[0], r[1], r[2]) for r in WAITING]:
            c.execute(text("INSERT INTO customers(customer_id,name,phone) VALUES(:id,:name,:phone)"),
                      {"id": cid, "name": name, "phone": phone})
        for tid, name in TECHS:
            c.execute(text("INSERT INTO technicians VALUES(:id,:name)"), {"id": tid, "name": name})
        for cid, _, _, position in WAITING:
            c.execute(text("INSERT INTO waiting_list VALUES(:id,:pos)"), {"id": cid, "pos": position})
        for vid, cid, tid, slot in INITIAL_VISITS:
            c.execute(text("INSERT INTO visits VALUES(:vid,:cid,:day,'booked')"),
                      {"vid": vid, "cid": cid, "day": TOMORROW})
            c.execute(text("INSERT INTO final_schedule VALUES(:vid,:cid,:tid,:day,:slot,'booked',:reason)"),
                      {"vid": vid, "cid": cid, "tid": tid, "day": TOMORROW, "slot": slot,
                       "reason": "Existing booking, not yet called."})
    for collection in ("transcripts", "extracted_details", "decision_logs"):
        mongo[collection].delete_many({})

class RepairDetails(BaseModel):
    appliance_problem: str | None = Field(description="Problem with the appliance, in English")
    address_landmark: str | None = Field(description="Address landmark, in English")
    preferred_time_slot: str | None = Field(description="Exact HH:00-HH:00, or customer's vague words")
    intent: Literal["details", "not_home", "reschedule", "cancel", "question", "opt_out"]
    question: str | None
    urgent: bool
    unclear: bool

class RagAnswer(BaseModel):
    answerable: bool
    answer: str

FAQ = [("Can I reschedule my visit?", "Yes. A new time depends on technician availability."),
       ("What should I do if an appliance has a burning smell?", "Stop using it and contact the service team immediately."),
       ("Does someone need to be at home?", "Yes. Someone must be at home during the visit slot.")]
PRICES = [("Inspection visit, any appliance", "199 INR"), ("AC filter cleaning", "349 INR"),
          ("Washing machine drum cleaning", "399 INR")]
DETAIL_PROMPT = ChatPromptTemplate.from_messages([("system", """Extract facts from Hindi or English. Do not invent; null when absent. Describe in English.
Exact valid slots: {slots}. Keep vague times in the customer's words. Not home is not cancellation.
Use cancel only for explicit cancellation, reschedule for another time, question for a question.
Burning, smoke, sparks or shock means urgent. Set unclear only when genuinely unintelligible."""), ("human", "{reply}")])
RAG_PROMPT = ChatPromptTemplate.from_messages([("system", "Answer only using this knowledge. If it does not answer directly, answerable=false. Repair prices are not listed and cannot be inferred. Never give repair instructions.\nKnowledge:\n{knowledge}"), ("human", "{question}")])

def services(engine, mongo):
    llm = ChatOpenAI(model="gpt-4o-mini", temperature=0, timeout=25, max_retries=1)
    details_chain = DETAIL_PROMPT | llm.with_structured_output(RepairDetails)
    knowledge = [f"Question: {q}\nAnswer: {a}" for q, a in FAQ]
    knowledge += [f"Price list: {service} costs {price}." for service, price in PRICES]
    store = InMemoryVectorStore.from_texts(knowledge, OpenAIEmbeddings(model="text-embedding-3-small"))
    rag_chain = RAG_PROMPT | llm.with_structured_output(RagAnswer)
    return details_chain, store, rag_chain

def extract(reply, chain):
    try: d = chain.invoke({"reply": reply, "slots": ", ".join(SLOTS)}).model_dump()
    except Exception: d = dict(appliance_problem=None, address_landmark=None, preferred_time_slot=None,
                               intent="details", question=None, urgent=False, unclear=True)
    low = reply.lower()
    if re.search(r"burn|smoke|spark|fire|shock|जलने|धुआ|चिंगारी|करंट|jalne|dhuan", low, re.I): d["urgent"] = True
    if re.search(r"not be home|won't be home|घर पर नहीं", low, re.I) and "cancel" not in low: d["intent"] = "not_home"
    if re.search(r"maybe|perhaps|sometime|after lunch|shayad|शायद", low, re.I): d["preferred_time_slot"] = reply
    return d

def merge(old, new):
    out = dict(old)
    for k in ("appliance_problem", "address_landmark", "preferred_time_slot", "question"):
        if new.get(k): out[k] = new[k]
    if new.get("intent") != "details": out["intent"] = new["intent"]
    out["urgent"] = old.get("urgent", False) or new.get("urgent", False)
    out["unclear"] = new.get("unclear", False)
    return out

def build_graph(engine, mongo, details_chain, store, rag_chain):
    class State(TypedDict, total=False):
        customer_id: str; thread_id: str; event: dict; phase: str; status: str; details: dict; transcript: list
        attempt: int; action: str; needs_human: bool; reason: str; unanswered: str

    def log_turn(s, speaker, message): s["transcript"].append({"speaker": speaker, "text": message})
    def input_step(s):
        event=s["event"]; cid=s["customer_id"]
        with engine.begin() as c:
            customer=c.execute(text("SELECT opted_out FROM customers WHERE customer_id=:id"), {"id":cid}).mappings().first()
            if not customer: raise ValueError(f"Unknown customer: {cid}")
            if customer["opted_out"]:
                s.update(phase="decision", status="call_blocked", reason="Customer opted out earlier; no call was made.")
                return s
            if s.get("phase", "call") == "call":
                key=event.get("key"); attempt=s.get("attempt",0)+1; s["attempt"]=attempt
                if attempt == 1: log_turn(s,"Agent",MENU)
                if key != "no answer": log_turn(s,"Customer",key)
                status={"1":"confirmed","2":"cancelled","3":"reschedule_requested"}.get(key,"no_answer" if key=="no answer" else "invalid_input")
                c.execute(text("INSERT INTO call_responses(call_id,customer_id,attempt,response,status) VALUES(:x,:id,:a,:r,:s)"),
                          {"x":str(uuid.uuid4()),"id":cid,"a":attempt,"r":None if key=="no answer" else key,"s":status})
                if status=="invalid_input" and attempt<2:
                    log_turn(s,"Agent","That key is not valid. Please press 1, 2 or 3."); s["phase"]="call"
                elif status in ("confirmed","reschedule_requested"):
                    log_turn(s,"Agent","Thank you. Please tell us the appliance problem, a landmark and your preferred time.")
                    s.update(status=status,phase="details")
                elif status=="cancelled":
                    log_turn(s,"Agent","To confirm: should I cancel tomorrow's visit? Reply yes to cancel or no to keep it.")
                    s.update(status="cancel_pending",phase="cancel_confirm")
                else:
                    s.update(status=status,phase="decision")
                return s
        phase=s.get("phase")
        if phase=="details":
            reply=event.get("reply","").strip(); log_turn(s,"Customer",reply)
            if re.search(r"do not call|don't call|stop calling|कॉल मत|फोन मत",reply,re.I):
                with engine.begin() as c: c.execute(text("UPDATE customers SET opted_out=true WHERE customer_id=:id"),{"id":cid})
                s.update(status="do_not_call",phase="decision"); return s
            d=merge(s.get("details",{}),extract(reply,details_chain)); s["details"]=d
            if d.get("question"):
                docs=store.similarity_search(d["question"],k=4)
                answer=rag_chain.invoke({"knowledge":"\n".join(x.page_content for x in docs),"question":d["question"]})
                log_turn(s,"Agent",answer.answer if answer.answerable else DONT_KNOW)
                if not answer.answerable: s["unanswered"]=d["question"]
                d["question"]=None
            if d.get("intent")=="cancel":
                log_turn(s,"Agent","To confirm: should I cancel tomorrow's visit? Reply yes to cancel or no to keep it.")
                s["phase"]="cancel_confirm"
            elif d.get("intent")=="not_home" and not d.get("preferred_time_slot"):
                log_turn(s,"Agent","Would you like to reschedule or cancel? If rescheduling, which hour?"); s["phase"]="details"
            elif d.get("urgent") or d.get("question") is None and s.get("unanswered"):
                s["phase"]="decision"
            else:
                slot=d.get("preferred_time_slot")
                if slot and slot not in SLOTS:
                    log_turn(s,"Agent","Which exact hour suits you? For example, 2 PM to 3 PM.")
                    s["phase"]="details"; return s
                missing=[("appliance_problem","What problem is the appliance having?"),("address_landmark","Please tell us a landmark near your address."),("preferred_time_slot","Which exact hour suits you? For example, 2 PM to 3 PM.")]
                nxt=next((q for f,q in missing if not d.get(f)),None)
                if nxt: log_turn(s,"Agent",nxt); s["phase"]="details"
                else: s["phase"]="decision"
            return s
        if phase=="cancel_confirm":
            reply=event.get("reply","").strip(); log_turn(s,"Customer",reply)
            if re.search(r"^(yes|y|हाँ|हां|जी|cancel|confirm)$",reply,re.I): s["status"]="cancelled"
            elif re.search(r"^(no|n|नहीं|नही)$",reply,re.I): s["status"]="cancel_declined"
            else: s["status"]="cancel_unclear"
            s["phase"]="decision"; return s
        if phase=="choose_slot":
            reply=event.get("reply","").strip(); log_turn(s,"Customer",reply)
            d=merge(s.get("details",{}),extract(reply,details_chain)); s["details"]=d
            s["phase"]="decision"; return s
        return s

    def decide(s):
        cid=s["customer_id"]; status=s["status"]; d=s.get("details",{})
        with engine.begin() as c:
            row=c.execute(text("SELECT v.visit_id,s.technician_id,s.slot FROM visits v LEFT JOIN final_schedule s USING(visit_id) WHERE v.customer_id=:id"),{"id":cid}).mappings().first()
            if status=="call_blocked": action, human, reason="no_call",False,s.get("reason","Call blocked")
            elif status=="cancel_declined": action,human,reason="keep",False,"Customer declined cancellation; original visit kept."
            elif status in ("no_answer","invalid_input","do_not_call","cancel_unclear"):
                action,human,reason="human_review",True,{"no_answer":"No answer; slot kept for staff follow-up.","invalid_input":"No valid key after two tries; slot kept.","do_not_call":"Opt-out recorded; staff must handle the visit.","cancel_unclear":"Cancellation was unclear; visit kept."}[status]
            elif d.get("urgent"): action,human,reason="human_review",True,"URGENT: possible fire or electrical hazard."
            elif status=="cancelled":
                old_tid, old_slot = row["technician_id"], row["slot"]
                c.execute(text("DELETE FROM final_schedule WHERE visit_id=:id"),{"id":row["visit_id"]})
                c.execute(text("UPDATE visits SET status='cancelled' WHERE visit_id=:id"),{"id":row["visit_id"]})
                waiting=c.execute(text("""SELECT w.customer_id,w.position FROM waiting_list w JOIN customers c USING(customer_id)
                    WHERE NOT c.opted_out AND NOT EXISTS(SELECT 1 FROM visits v WHERE v.customer_id=w.customer_id AND v.status<>'cancelled')
                    ORDER BY w.position LIMIT 1""")).mappings().first()
                if waiting:
                    new_id=f"A-{waiting['customer_id']}"
                    c.execute(text("INSERT INTO visits VALUES(:vid,:cid,:day,'from_waiting_list')"),{"vid":new_id,"cid":waiting['customer_id'],"day":TOMORROW})
                    c.execute(text("INSERT INTO final_schedule VALUES(:vid,:cid,:tid,:day,:slot,'from_waiting_list',:reason)"),
                        {"vid":new_id,"cid":waiting['customer_id'],"tid":old_tid,"day":TOMORROW,"slot":old_slot,"reason":f"Waiting list position {waiting['position']} fills cancelled visit."})
                    freed_note=f" {old_slot} offered to waiting list position {waiting['position']}."
                else: freed_note=f" {old_slot} is now open."
                action,human,reason="cancel",False,"Customer confirmed cancellation; visit removed from tomorrow's schedule."+freed_note
            else:
                slot=d.get("preferred_time_slot"); valid=slot in SLOTS
                if slot and not valid: action,human,reason="human_review",True,f"Unclear time '{slot}'; original visit kept."
                elif d.get("intent") in ("not_home","reschedule") and not valid: action,human,reason="human_review",True,"Wants a change but gave no exact new time; original visit kept."
                elif s.get("unanswered"): action,human,reason="human_review",True,f"Agent does not know the answer to: '{s['unanswered']}'"
                elif d.get("unclear") or not d.get("appliance_problem") or not d.get("address_landmark"):
                    action,human,reason="human_review",True,"Appliance problem or landmark is missing or unclear."
                elif valid and slot != row["slot"]:
                    # Any technician can take any visit. The unique constraint is the final guard.
                    candidate=c.execute(text("SELECT technician_id FROM technicians t WHERE NOT EXISTS (SELECT 1 FROM final_schedule x WHERE x.technician_id=t.technician_id AND x.visit_date=:day AND x.slot=:slot) ORDER BY (t.technician_id=:old) DESC,t.technician_id LIMIT 1"),{"day":TOMORROW,"slot":slot,"old":row["technician_id"]}).scalar()
                    if not candidate:
                        free=[]
                        for offered in SLOTS:
                            exists=c.execute(text("""SELECT 1 FROM technicians t WHERE NOT EXISTS
                                (SELECT 1 FROM final_schedule s WHERE s.technician_id=t.technician_id
                                 AND s.visit_date=:day AND s.slot=:slot) LIMIT 1"""),
                                {"day":TOMORROW,"slot":offered}).first()
                            if exists: free.append(offered)
                            if len(free)==3: break
                        if free:
                            s["phase"]="choose_slot"; s["reason"]=f"{slot} is full. Available slots: {', '.join(free)}. Which would you like?"
                            log_turn(s,"Agent",s["reason"]); return s
                        action,human,reason="human_review",True,f"{slot} is full and no alternative is free; original visit kept."
                    else:
                        old_tid, old_slot = row["technician_id"], row["slot"]
                        try:
                            c.execute(text("UPDATE final_schedule SET technician_id=:tid,slot=:slot,status='rescheduled',reason=:reason WHERE visit_id=:id"),
                                      {"tid":candidate,"slot":slot,"id":row["visit_id"],"reason":f"Customer moved visit; new time {slot}."})
                            c.execute(text("UPDATE visits SET status='rescheduled' WHERE visit_id=:id"),{"id":row["visit_id"]})
                            waiting=c.execute(text("""SELECT w.customer_id,w.position FROM waiting_list w JOIN customers c USING(customer_id)
                                WHERE NOT c.opted_out AND NOT EXISTS(SELECT 1 FROM visits v WHERE v.customer_id=w.customer_id AND v.status<>'cancelled')
                                ORDER BY w.position LIMIT 1""")).mappings().first()
                            freed_note=""
                            if waiting:
                                new_id=f"A-{waiting['customer_id']}"
                                c.execute(text("INSERT INTO visits VALUES(:vid,:cid,:day,'from_waiting_list')"),{"vid":new_id,"cid":waiting['customer_id'],"day":TOMORROW})
                                c.execute(text("INSERT INTO final_schedule VALUES(:vid,:cid,:tid,:day,:slot,'from_waiting_list',:reason)"),
                                    {"vid":new_id,"cid":waiting['customer_id'],"tid":old_tid,"day":TOMORROW,"slot":old_slot,"reason":f"Waiting list position {waiting['position']} fills moved visit."})
                                freed_note=f" {old_slot} offered to waiting list position {waiting['position']}."
                            action,human,reason="reschedule",False,f"Your visit is moved to {slot} with {candidate}.{freed_note}"
                        except IntegrityError: action,human,reason="human_review",True,"That slot was just booked; original visit kept."
                else:
                    action,human,reason="confirm",False,"Customer confirmed and gave all details."
                    c.execute(text("UPDATE final_schedule SET status='confirmed',reason=:r WHERE visit_id=:id"),{"r":reason,"id":row["visit_id"]})
                    c.execute(text("UPDATE visits SET status='confirmed' WHERE visit_id=:id"),{"id":row["visit_id"]})
            s.update(action=action,needs_human=human,reason=reason,phase="done")
            if human and row:
                rid=str(uuid.uuid4()); c.execute(text("UPDATE final_schedule SET status='needs_review',reason=:r WHERE visit_id=:id"),{"r":reason,"id":row["visit_id"]})
                c.execute(text("INSERT INTO human_reviews(review_id,customer_id,reason) VALUES(:rid,:cid,:r)"),{"rid":rid,"cid":cid,"r":reason})
        mongo.transcripts.insert_one({"customer_id":cid,"turns":s.get("transcript",[]),"created_at":TODAY.isoformat()})
        if d: mongo.extracted_details.insert_one({"customer_id":cid,"details":d,"created_at":TODAY.isoformat()})
        mongo.decision_logs.insert_one({"customer_id":cid,"call_status":status,"action":action,"needs_human":human,"reason":reason})
        log_turn(s,"Agent",reason)
        return s

    def route(s): return "decide" if s.get("phase")=="decision" else "input_step"
    g=StateGraph(State); g.add_node("input_step",input_step); g.add_node("decide",decide)
    g.add_conditional_edges(START,route,{"input_step":"input_step","decide":"decide"})
    g.add_conditional_edges("input_step",lambda s:"decide" if s.get("phase")=="decision" else END,{"decide":"decide",END:END})
    g.add_edge("decide",END)
    return g.compile(checkpointer=InMemorySaver())

def schedule_rows(engine):
    with engine.connect() as c:
        return [dict(r) for r in c.execute(text("""SELECT t.name AS technician,s.slot,c.name AS customer,s.status,s.reason
        FROM final_schedule s JOIN technicians t USING(technician_id) JOIN customers c USING(customer_id)
        WHERE s.visit_date=:day ORDER BY t.name,s.slot"""),{"day":TOMORROW}).mappings()]

def main():
    st.set_page_config(page_title="Shramii visit simulator",layout="wide")
    st.title("Repair visit confirmation")
    st.caption(f"Text simulation · tomorrow: {TOMORROW} · no phone calls")
    try:
        engine,mongo=connections(); initialize(engine)
        if "graph" not in st.session_state:
            if not os.getenv("OPENAI_API_KEY"): st.error("Fill OPENAI_API_KEY in .env."); return
            dc,vs,rc=services(engine,mongo); st.session_state.graph=build_graph(engine,mongo,dc,vs,rc)
        with engine.connect() as c:
            people=[dict(r) for r in c.execute(text("SELECT c.customer_id,c.name,v.status FROM customers c JOIN visits v USING(customer_id) ORDER BY c.customer_id")).mappings()]
        selected=st.selectbox("Customer",people,format_func=lambda p:f"{p['name']} ({p['customer_id']})")
        active_customer=st.session_state.get("active_customer_id")
        if active_customer is not None and active_customer != selected["customer_id"]:
            st.session_state.pop("active_call",None)
        st.session_state.active_customer_id=selected["customer_id"]
        if st.button("Start / reset this call"):
            st.session_state.active_call={"customer_id":selected["customer_id"],"thread_id":str(uuid.uuid4()),"phase":"call","attempt":0,"transcript":[],"details":{}}
        state=st.session_state.get("active_call")
        if state and state.get("customer_id") != selected["customer_id"]:
            state=None
        if state and state.get("phase")!="done":
            if state.get("phase")=="call":
                key=st.radio(MENU,["1","2","3","wrong key","no answer"],horizontal=True)
                if st.button("Submit keypress / answer"):
                    actual={"wrong key":"7"}.get(key,key); conf={"configurable":{"thread_id":state["thread_id"]}}
                    updated=st.session_state.graph.invoke({**state,"event":{"key":actual}},conf); st.session_state.active_call=updated; st.rerun()
            else:
                prompt="Confirm cancellation? Reply yes or no." if state.get("phase")=="cancel_confirm" else "Customer reply (Hindi or English)"
                with st.form("reply"):
                    reply=st.text_input(prompt); submitted=st.form_submit_button("Send reply")
                if submitted and reply:
                    updated=st.session_state.graph.invoke({**state,"event":{"reply":reply}}, {"configurable":{"thread_id":state["thread_id"]}})
                    st.session_state.active_call=updated; st.rerun()
            st.subheader("Conversation"); st.write("\n\n".join(f"**{t['speaker']}:** {t['text']}" for t in state.get("transcript",[])) or "Waiting for first input.")
            if state.get("details"): st.subheader("Extracted JSON"); st.json(state["details"])
            if state.get("reason"): st.info(f"Decision: {state.get('action','pending')} · {state['reason']}")
        left,right=st.columns(2)
        with left:
            st.subheader("Tomorrow by technician"); st.dataframe(schedule_rows(engine),use_container_width=True,hide_index=True)
        with right:
            st.subheader("Human review queue")
            with engine.connect() as c: reviews=[dict(r) for r in c.execute(text("SELECT review_id,customer_id,reason,created_at FROM human_reviews WHERE status='open' ORDER BY created_at")).mappings()]
            for r in reviews:
                st.write(f"**{r['customer_id']}** · {r['reason']}")
                with st.form(f"resolve_{r['review_id']}"):
                    resolution=st.text_input("Resolution",key=f"res_{r['review_id']}")
                    if st.form_submit_button("Resolve") and resolution:
                        with engine.begin() as c: c.execute(text("UPDATE human_reviews SET status='resolved',resolution=:x WHERE review_id=:id"),{"x":resolution,"id":r['review_id']})
                        mongo.decision_logs.update_one({"customer_id":r["customer_id"],"needs_human":True},{"$set":{"human_resolution":resolution}},sort=[("_id",-1)])
                        st.rerun()
        if st.button("Reset mock data"):
            reset_data(engine,mongo); st.session_state.clear(); st.rerun()
    except Exception as e:
        logging.exception("Streamlit app error")
        st.error(f"Could not connect or start: {e}")

if __name__ == "__main__": main()
