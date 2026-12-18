import asyncio
import uuid
from datetime import datetime, timezone, timedelta
from typing import List, Optional
from fastapi import APIRouter, HTTPException, Request, Depends

from db import db
from models import (BriefingIn, BriefingItem, BriefingListOut, AskIn, AskOut,
                    ExplainIn, ExplainOut, ArticleQAIn, ArticleQA, DebateOut, DebateSide,
                    VerifyOut, VerifyCriterion, VerifyScoresIn, TimelineOut, TimelineEvent,
                    TOPIC_KEY_BY_LABEL, TOPIC_SCOPES)
from llm import llm_json, llm_json_grounded, llm_text, sys_for, new_session
from log import log
from security import current_user
from services.dedup import drop_duplicates
from services.ratelimit import check_rate, client_key

router = APIRouter(prefix="/api", tags=["news"])


# ---------- BRIEFINGS ----------
FRESH_HOURS = 6          # entro questo tempo la home riusa quanto già generato
RECENT_WINDOW_HOURS = 48  # finestra entro cui una notizia è considerata "già uscita"
MIN_CACHED_ITEMS = 2      # sotto questa soglia vale la pena rigenerare
FAIL_COOLDOWN_SECONDS = 600
OWN_HISTORY_DAYS = 30     # quanto indietro guardare i titoli già usciti nello stesso argomento:
                          # il modello pesca dagli ultimi 12 mesi, con 7 giorni riproponeva gli stessi fatti
OWN_AVOID_MAX = 100       # fatti distinti dell'argomento passati al prompt come "già usciti"

# Quando il servizio IA è giù o a quota esaurita, ogni apertura della home ritentava la
# generazione e restava in attesa per decine di secondi prima di fallire. Dopo un errore
# l'argomento resta in pausa per qualche minuto e si servono subito le ultime notizie note.
_fail_until: dict = {}


def _in_cooldown(topic: str, language: str) -> bool:
    until = _fail_until.get((topic, language))
    return bool(until and until > datetime.now(timezone.utc))


def _pause_topic(topic: str, language: str) -> None:
    _fail_until[(topic, language)] = datetime.now(timezone.utc) + timedelta(seconds=FAIL_COOLDOWN_SECONDS)


async def _cached_items(topic: str, language: str, since: Optional[str] = None, limit: int = 6) -> List[dict]:
    query = {"topic": topic, "language": language}
    if since:
        query["generated_at"] = {"$gte": since}
    return await db.briefings.find(query, {"_id": 0}).sort("generated_at", -1).to_list(limit)


async def _recent_headlines(language: str, limit: int = 80) -> List[dict]:
    """Titoli usciti nelle ultime ore, con il loro argomento."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=RECENT_WINDOW_HOURS)).isoformat()
    docs = await db.briefings.find(
        {"language": language, "generated_at": {"$gte": cutoff}},
        {"_id": 0, "headline": 1, "topic": 1},
    ).sort("generated_at", -1).to_list(limit)
    return [d for d in docs if d.get("headline")]


async def _own_headlines(topic: str, language: str, limit: int = 600) -> List[str]:
    """Fatti distinti già usciti nell'argomento negli ultimi OWN_HISTORY_DAYS giorni.
    Senza questi, con molti argomenti la lista delle 48 ore si riempiva di altri temi e il
    modello riproponeva ogni giorno gli stessi fatti dello stesso argomento.
    Si leggono tutti i titoli del periodo (prima solo gli ultimi 50: con una generazione
    ogni 6 ore coprivano 2-3 giorni, non 30) e si comprimono le riscritture dello stesso
    fatto, così la lista per il prompt resta corta ma copre tutto il mese."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=OWN_HISTORY_DAYS)).isoformat()
    docs = await db.briefings.find(
        {"topic": topic, "language": language, "generated_at": {"$gte": cutoff}},
        {"_id": 0, "headline": 1},
    ).sort("generated_at", -1).to_list(limit)
    heads = [d["headline"] for d in docs if d.get("headline")]
    return [heads[i] for i in drop_duplicates(heads)]


def _scope_for(topic: str, kind: str, language: str) -> str:
    """Confine tematico dell'argomento: evita che argomenti vicini raccontino lo stesso fatto."""
    if kind and kind != "topic":
        return ""
    key = TOPIC_KEY_BY_LABEL.get((topic or "").strip().lower())
    scope = TOPIC_SCOPES.get(key)
    if not scope:
        return ""
    return scope[0] if language == "it" else scope[1]


def _focus_prompt(topic: str, kind: str, source: Optional[str], language: str) -> str:
    if language == "en":
        if kind == "person":
            return f'recent news about the public figure "{topic}" — their statements, decisions, context around them.'
        if kind == "telegram":
            src = f' (telegram channel: {source})' if source else ""
            return f'recent news and content in the topic area of the telegram channel "{topic}"{src}. If you cannot access the channel directly, explicitly say you are reporting adjacent-topic news.'
        if kind == "hashtag":
            return f'recent conversations and news around the hashtag "{topic}" (or related topic area). If you cannot access social media in real time, describe the known phenomenon and discussed themes.'
        if kind == "channel":
            src = f' ({source})' if source else ""
            return f'recent news and outputs of the information channel "{topic}"{src}. If you cannot access it directly, report the channel\'s typical editorial area.'
        return f'news about the topic: "{topic}".'
    else:
        if kind == "person":
            return f'notizie recenti che riguardano la persona "{topic}" — sue dichiarazioni pubbliche, decisioni, contesto attorno.'
        if kind == "telegram":
            src = f' (canale telegram: {source})' if source else ""
            return f'notizie e contenuti recenti nell\'ambito del canale telegram "{topic}"{src}. Se non hai accesso diretto al canale, indica esplicitamente che stai riportando notizie affini all\'area tematica.'
        if kind == "hashtag":
            return f'conversazioni e notizie recenti attorno all\'hashtag "{topic}" (o area tematica correlata). Se non hai accesso ai social in tempo reale, descrivi il fenomeno noto e i temi discussi.'
        if kind == "channel":
            src = f' ({source})' if source else ""
            return f'notizie e uscite recenti del canale informativo "{topic}"{src}. Se non hai accesso diretto, riporta l\'area editoriale tipica del canale.'
        return f'notizie sull\'argomento: "{topic}".'


async def generate_briefing(topic: str, language: str, kind: str = "topic", source: Optional[str] = None) -> List[BriefingItem]:
    lang_label = "italiano" if language == "it" else "English"
    focus = _focus_prompt(topic, kind, source, language)
    scope = _scope_for(topic, kind, language)

    # Il modello, lasciato solo con l'etichetta dell'argomento, ripropone la notizia più
    # grossa del giorno per ogni argomento vicino. Gli si passa quindi cosa è già uscito.
    recent = await _recent_headlines(language)
    own = await _own_headlines(topic, language)
    # il taglio a 50 sull'unione faceva sparire le notizie degli altri argomenti (e la
    # parte più vecchia della storia propria): ognuna ha la sua quota
    avoid = list(dict.fromkeys(own[:OWN_AVOID_MAX] + [d["headline"] for d in recent if d.get("topic") != topic][:30]))
    others = [d["headline"] for d in recent if d.get("topic") != topic]
    listed = "\n".join(f"- {h}" for h in avoid)

    if language == "en":
        scope_block = f"SCOPE OF THIS TOPIC (stay inside it): {scope}\n" if scope else ""
        avoid_block = (
            "ALREADY PUBLISHED IN THE APP — do not repeat these stories, not even "
            f"reworded. Pick different facts:\n{listed}\n" if avoid else ""
        )
        prompt = f"""Generate 5 news briefings: {focus}
{scope_block}Priority: recent news (last 12 months) overlooked by mainstream media, concrete data, inventions, laws, discoveries, polls, real trends.
The 5 briefings must cover 5 distinct events, not five angles on the same one.
{avoid_block}Answer ONLY in {lang_label}.

Respond STRICTLY with valid JSON:
{{
  "items": [
    {{
      "headline": "short clear title",
      "summary": "2-3 simple sentences (non-technical)",
      "key_facts": ["fact 1 with numbers/dates", "fact 2", "fact 3"],
      "sources_hint": ["source type"]
    }}
  ]
}}
No text outside the JSON. Do not invent specific data if uncertain."""
    else:
        scope_block = f"AMBITO DI QUESTO ARGOMENTO (resta dentro questo confine): {scope}\n" if scope else ""
        avoid_block = (
            "NOTIZIE GIÀ PUBBLICATE NELL'APP — non riproporle, nemmeno riformulate. "
            f"Scegli fatti diversi:\n{listed}\n" if avoid else ""
        )
        prompt = f"""Genera 5 briefing di notizie: {focus}
{scope_block}Priorità: notizie recenti (ultimi 12 mesi) trascurate dai media mainstream, dati concreti, invenzioni, leggi, scoperte, sondaggi, tendenze reali.
I 5 briefing devono riguardare 5 fatti distinti, non cinque angolazioni dello stesso fatto.
{avoid_block}Rispondi SOLO in {lang_label}.

Rispondi ESCLUSIVAMENTE con JSON valido:
{{
  "items": [
    {{
      "headline": "titolo breve e chiaro",
      "summary": "riassunto in 2-3 frasi semplici (adatte a persone non tecniche)",
      "key_facts": ["fatto 1 con numeri/date", "fatto 2", "fatto 3"],
      "sources_hint": ["tipo di fonte"]
    }}
  ]
}}
Nessun testo fuori dal JSON. Non inventare dati specifici se non ne sei sicuro."""
    session_id = new_session("briefing")
    data, sources = await llm_json_grounded(session_id, sys_for(language), prompt)

    raw = [it for it in (data.get("items") or [])
           if isinstance(it, dict) and str(it.get("headline", "")).strip()][:6]
    # Il divieto nel prompt non basta sempre: si scartano comunque i titoli che raccontano
    # una notizia già uscita in un ALTRO argomento (o ripetuta dentro la stessa risposta).
    # Le repliche nello stesso argomento restano: uno sviluppo del giorno dopo è legittimo.
    keep = drop_duplicates([it["headline"] for it in raw], known=others)
    if len(keep) < len(raw):
        log.info(f"briefing '{topic}': {len(raw) - len(keep)} notizie scartate perché già uscite altrove")
    raw = [raw[i] for i in keep]

    now = datetime.now(timezone.utc).isoformat()
    items = []
    for it in raw:
        items.append(BriefingItem(
            id=str(uuid.uuid4()),
            topic=topic,
            headline=it.get("headline", ""),
            summary=it.get("summary", ""),
            key_facts=it.get("key_facts", []) or [],
            sources_hint=it.get("sources_hint", []) or [],
            # ponytail: il grounding è per risposta, non per singola notizia → stesse fonti
            # su tutti e 5 gli item. Per fonti per-articolo servirebbe una call per item.
            sources=sources,
            language=language,
            generated_at=now,
        ))
    return items


# Generazioni in corso per (argomento, lingua): due richieste sullo stesso argomento
# (due utenti, doppio click, home + digest) aspettano la stessa chiamata IA invece di
# lanciarne due.
_inflight: dict = {}


async def _generate_and_store(inp: BriefingIn) -> List[BriefingItem]:
    try:
        items = await generate_briefing(inp.topic, inp.language, kind=inp.kind or "topic", source=inp.source)
    except HTTPException as e:
        log.warning(f"briefing '{inp.topic}': generazione non riuscita ({e.detail})")
        items = []
    except Exception as e:
        log.error(f"briefing '{inp.topic}': errore inatteso in generazione: {e}")
        items = []
    if items:
        await db.briefings.insert_many([i.model_dump() for i in items])
    else:
        # l'argomento va in pausa per qualche minuto, altrimenti ogni apertura della home
        # rilancerebbe la stessa generazione lenta (un refresh esplicito la salta)
        _pause_topic(inp.topic, inp.language)
    return items


def _generation(inp: BriefingIn) -> "asyncio.Task":
    key = (inp.topic, inp.language)
    task = _inflight.get(key)
    if task is None or task.done():
        task = asyncio.create_task(_generate_and_store(inp))
        _inflight[key] = task
        task.add_done_callback(lambda t: _inflight.pop(key, None) if _inflight.get(key) is t else None)
    return task


async def run_briefing(inp: BriefingIn, allow_stale: bool = False) -> BriefingListOut:
    """allow_stale: se le notizie in cache sono vecchie si rispondono subito e il rinnovo
    parte in background. Per la home: prima ogni click su un argomento non aggiornato da
    6 ore restava 20-60 secondi sullo scheletro di caricamento. Il digest invece vuole
    notizie fresche e aspetta."""
    def listing(docs: List[dict]) -> BriefingListOut:
        return BriefingListOut(topic=inp.topic, language=inp.language,
                               items=[BriefingItem(**d) for d in docs[:6]])

    if not inp.refresh:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=FRESH_HOURS)).isoformat()
        cached = await _cached_items(inp.topic, inp.language, since=cutoff)
        if len(cached) >= MIN_CACHED_ITEMS:
            return listing(cached)
        cooling = _in_cooldown(inp.topic, inp.language)
        if allow_stale or cooling:
            stale = await _cached_items(inp.topic, inp.language)
            if stale:
                if not cooling:
                    _generation(inp)
                return listing(stale)

    # shield: se il client chiude la connessione la generazione condivisa va avanti
    items = await asyncio.shield(_generation(inp))
    if items:
        return BriefingListOut(topic=inp.topic, language=inp.language, items=items)

    # Servizio IA giù, quota esaurita o risposta fatta di sole notizie già uscite: la home
    # mostrava "no items" come se l'argomento non esistesse. Le ultime notizie note, anche
    # di ieri, restano un contenuto valido; si resta a mani vuote solo se non ne esiste
    # nessuna.
    stale = await _cached_items(inp.topic, inp.language)
    if stale:
        log.info(f"briefing '{inp.topic}': servite {len(stale)} notizie dalla cache storica")
        return listing(stale)
    raise HTTPException(
        status_code=503,
        detail=("Notizie non disponibili al momento: riprova fra qualche minuto."
                if inp.language == "it" else
                "News unavailable right now: please try again in a few minutes."),
    )


@router.post("/news/briefing", response_model=BriefingListOut)
async def news_briefing(inp: BriefingIn):
    return await run_briefing(inp, allow_stale=True)


@router.get("/news/item/{briefing_id}", response_model=BriefingItem)
async def get_item(briefing_id: str):
    doc = await db.briefings.find_one({"id": briefing_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Non trovato")
    return BriefingItem(**doc)


@router.post("/news/deep-dive/{briefing_id}", response_model=BriefingItem)
async def deep_dive(briefing_id: str):
    doc = await db.briefings.find_one({"id": briefing_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Non trovato")
    if doc.get("real_reasons"):
        return BriefingItem(**doc)
    language = doc.get("language", "it")
    lang_label = "italiano semplice" if language == "it" else "simple English"
    prompt = f"""Fai un approfondimento serio sulla seguente notizia. Rispondi SOLO in {lang_label}, con parole comprensibili a chi non è esperto.

TITOLO: {doc['headline']}
RIASSUNTO: {doc['summary']}
FATTI CHIAVE: {doc.get('key_facts')}

Rispondi con JSON valido:
{{
  "real_reasons": "spiegazione onesta dei veri motivi/interessi in gioco (3-5 frasi). Se non ci sono prove pubbliche, dillo chiaramente.",
  "data_points": ["dato numerico o statistica 1", "dato 2", "dato 3"],
  "context": "contesto storico e politico rilevante in 2-4 frasi semplici",
  "sources_hint": ["tipologia di fonti da consultare per verificare"]
}}
Solo JSON, nessun altro testo."""
    session = new_session(f"deepdive-{briefing_id}")
    data, sources = await llm_json_grounded(session, sys_for(language), prompt)
    known = {s.get("url") for s in (doc.get("sources") or [])}
    updates = {
        "real_reasons": data.get("real_reasons"),
        "data_points": data.get("data_points", []) or [],
        "context": data.get("context"),
        "sources_hint": (doc.get("sources_hint") or []) + (data.get("sources_hint", []) or []),
        "sources": (doc.get("sources") or []) + [s for s in sources if s["url"] not in known],
    }
    await db.briefings.update_one({"id": briefing_id}, {"$set": updates})
    doc.update(updates)
    return BriefingItem(**doc)


# ---------- ASK (freeform) ----------
@router.post("/ask", response_model=AskOut)
async def ask(inp: AskIn):
    lang_label = "italiano" if inp.language == "it" else "English"
    prompt = f"""Un utente ti chiede di approfondire questa richiesta/notizia:

"{inp.question}"

Rispondi SOLO in {lang_label}, in modo onesto, chiaro e non tecnico. Distingui fatti da opinioni. Se non hai dati recenti, dillo apertamente.

Rispondi con JSON valido:
{{
  "answer": "risposta completa in 4-8 frasi",
  "key_points": ["punto 1", "punto 2", "punto 3"],
  "caveats": ["limite/incertezza 1 (opzionale)"]
}}
Solo JSON."""
    session = new_session("ask")
    data, sources = await llm_json_grounded(session, sys_for(inp.language), prompt)
    return AskOut(
        answer=data.get("answer", ""),
        key_points=data.get("key_points", []) or [],
        caveats=data.get("caveats", []) or [],
        sources=sources,
    )


# ---------- EXPLAIN WORD ----------
@router.post("/explain", response_model=ExplainOut)
async def explain_word(inp: ExplainIn):
    word = (inp.word or "").strip()
    if not word:
        raise HTTPException(status_code=400, detail="Parola mancante")
    if len(word) > 120:
        raise HTTPException(status_code=400, detail="Selezione troppo lunga")
    key = f"{inp.language}:{word.lower()}"
    cached = await db.explanations.find_one({"key": key}, {"_id": 0})
    if cached:
        return ExplainOut(word=word, explanation=cached["explanation"])
    lang_label = "italiano molto semplice, come parlassi a un anziano" if inp.language == "it" else "very simple English, as if explaining to a child"
    ctx = f"\nContesto in cui appare: \"{inp.context[:400]}\"" if inp.context else ""
    prompt = f"""Spiega in {lang_label} il significato di questa parola o espressione:

PAROLA: "{word}"{ctx}

Rispondi in massimo 2 frasi (max 45 parole totali). Nessuna introduzione, nessuna citazione. Solo la spiegazione chiara."""
    session = new_session("explain")
    txt = await llm_text(session, sys_for(inp.language), prompt)
    explanation = txt.strip().strip('"').strip("'")
    await db.explanations.update_one(
        {"key": key},
        {"$set": {"key": key, "word": word, "language": inp.language, "explanation": explanation}},
        upsert=True,
    )
    return ExplainOut(word=word, explanation=explanation)


# ---------- ARTICLE Q&A ----------
@router.get("/news/{briefing_id}/qa", response_model=List[ArticleQA])
async def list_article_qa(briefing_id: str):
    docs = await db.article_qas.find({"briefing_id": briefing_id}, {"_id": 0}).sort("created_at", -1).to_list(50)
    return [ArticleQA(**d) for d in docs]


@router.post("/news/{briefing_id}/qa", response_model=ArticleQA)
async def add_article_qa(briefing_id: str, inp: ArticleQAIn, request: Request, user=Depends(current_user)):
    ck = client_key(request, user)
    check_rate(f"qa-min:{ck}", max_events=3, window_seconds=60)
    check_rate(f"qa-hour:{ck}", max_events=20, window_seconds=3600)
    doc = await db.briefings.find_one({"id": briefing_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Notizia non trovata")
    language = doc.get("language", "it")
    lang_label = "italiano semplice" if language == "it" else "simple English"
    prompt = f"""L'utente ha una domanda specifica su questa notizia. Rispondi SOLO in {lang_label} in modo chiaro e onesto (max 5 frasi + punti chiave). Se non hai dati sufficienti dillo.

NOTIZIA:
Titolo: {doc.get('headline','')}
Riassunto: {doc.get('summary','')}
Fatti: {doc.get('key_facts',[])}
{'Motivi reali: ' + doc['real_reasons'] if doc.get('real_reasons') else ''}
{'Contesto: ' + doc['context'] if doc.get('context') else ''}

DOMANDA DELL'UTENTE: "{inp.question}"

Rispondi con JSON valido:
{{
  "answer": "risposta diretta, 3-5 frasi",
  "key_points": ["punto 1", "punto 2", "punto 3"]
}}
Solo JSON."""
    session = new_session(f"qa-{briefing_id}")
    data = await llm_json(session, sys_for(language), prompt)
    qa = {
        "id": str(uuid.uuid4()),
        "briefing_id": briefing_id,
        "question": inp.question.strip(),
        "answer": data.get("answer", ""),
        "key_points": data.get("key_points", []) or [],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "author_id": user["id"] if user else None,
        "author_name": (user.get("name") or user["email"].split("@")[0]) if user else None,
    }
    await db.article_qas.insert_one(qa)
    return ArticleQA(**qa)


# ---------- DEBATE ----------
@router.post("/news/{briefing_id}/debate", response_model=DebateOut)
async def debate(briefing_id: str, refresh: bool = False):
    doc = await db.briefings.find_one({"id": briefing_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Notizia non trovata")
    language = doc.get("language", "it")
    if not refresh:
        cached = await db.debates.find_one({"briefing_id": briefing_id, "language": {"$in": [None, language]}}, {"_id": 0})
        if cached:
            return DebateOut(**cached)
    lang_label = "italiano" if language == "it" else "English"
    prompt = f"""Simula un dibattito serio tra 3 punti di vista contrastanti ma competenti sulla seguente notizia. Non fare macchiette: ognuno deve avere una posizione difendibile con argomenti sostanziali.

NOTIZIA:
Titolo: {doc.get('headline','')}
Riassunto: {doc.get('summary','')}
Fatti: {doc.get('key_facts',[])}

Scegli 3 personaggi/ruoli reali e distinti. Rispondi SOLO in {lang_label}.

Rispondi con JSON valido:
{{
  "sides": [
    {{"persona": "Ruolo/tipo di esperto 1", "stance": "tesi sintetica in 1 frase", "arguments": ["arg 1 con dati/logica", "arg 2", "arg 3"]}},
    {{"persona": "Ruolo 2", "stance": "tesi in contrasto", "arguments": ["arg 1", "arg 2", "arg 3"]}},
    {{"persona": "Ruolo 3", "stance": "prospettiva alternativa", "arguments": ["arg 1", "arg 2", "arg 3"]}}
  ],
  "synthesis": "3-4 frasi che evidenziano punti di accordo e disaccordo genuini, senza appiattire"
}}
Solo JSON."""
    session = new_session(f"debate-{briefing_id}")
    data = await llm_json(session, sys_for(language), prompt)
    sides = [DebateSide(**s) for s in data.get("sides", [])[:4]]
    out = DebateOut(
        briefing_id=briefing_id,
        sides=sides,
        synthesis=data.get("synthesis", ""),
        language=language,
        generated_at=datetime.now(timezone.utc).isoformat(),
    )
    await db.debates.update_one({"briefing_id": briefing_id, "language": out.language}, {"$set": out.model_dump()}, upsert=True)
    return out


# ---------- STORICO / TIMELINE ----------
@router.post("/news/{briefing_id}/timeline", response_model=TimelineOut)
async def timeline(briefing_id: str, refresh: bool = False):
    """Sunto storico: la sequenza di eventi che ha portato alla situazione attuale."""
    doc = await db.briefings.find_one({"id": briefing_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Notizia non trovata")
    language = doc.get("language", "it")
    if not refresh:
        cached = await db.timelines.find_one({"briefing_id": briefing_id, "language": language}, {"_id": 0})
        if cached:
            return TimelineOut(**cached)

    year = datetime.now(timezone.utc).year
    if language == "en":
        prompt = f"""Reconstruct the historical sequence of events that led to the situation described below. Explain HOW we got here, not just what is happening now.

STORY:
Title: {doc.get('headline','')}
Summary: {doc.get('summary','')}
Facts: {doc.get('key_facts',[])}
{'Context: ' + doc['context'] if doc.get('context') else ''}

Go back as far as needed for the reader to understand the roots (decades if relevant). Use verifiable dated events only: if a date is uncertain, say so in the date field (e.g. "early 1990s"). Do not invent events. The last events must reach as close as possible to {year}.

Respond with valid JSON:
{{
  "summary": "5-8 sentences narrating how the current situation was reached, causes and chain of consequences",
  "events": [
    {{"date": "year or date", "title": "short event title", "description": "1-2 factual sentences", "significance": "why it mattered for what came after"}}
  ],
  "turning_points": ["the 2-4 moments that changed the trajectory"],
  "open_questions": ["what is still undecided or disputed today"]
}}
Between 6 and 12 events, chronological order, oldest first. JSON only."""
    else:
        prompt = f"""Ricostruisci la sequenza storica di eventi che ha portato alla situazione descritta qui sotto. Spiega COME ci siamo arrivati, non solo cosa sta succedendo adesso.

NOTIZIA:
Titolo: {doc.get('headline','')}
Riassunto: {doc.get('summary','')}
Fatti: {doc.get('key_facts',[])}
{'Contesto: ' + doc['context'] if doc.get('context') else ''}

Risali indietro quanto serve perché il lettore capisca le radici (anche decenni, se rilevante). Usa solo eventi datati e verificabili: se una data è incerta scrivilo nel campo data (es. "primi anni '90"). Non inventare eventi. Gli ultimi eventi devono arrivare il più vicino possibile al {year}.

Rispondi con JSON valido:
{{
  "summary": "5-8 frasi che raccontano come si è arrivati alla situazione attuale, cause e catena di conseguenze",
  "events": [
    {{"date": "anno o data", "title": "titolo breve dell'evento", "description": "1-2 frasi fattuali", "significance": "perché ha contato per quello che è venuto dopo"}}
  ],
  "turning_points": ["i 2-4 momenti che hanno cambiato la traiettoria"],
  "open_questions": ["cosa resta ancora indeciso o conteso oggi"]
}}
Da 6 a 12 eventi, in ordine cronologico, dal più antico. Solo JSON."""

    session = new_session(f"timeline-{briefing_id}")
    data = await llm_json(session, sys_for(language), prompt)
    events = []
    for e in (data.get("events") or [])[:14]:
        if not isinstance(e, dict):
            continue
        title = str(e.get("title", "")).strip()
        if not title:
            continue
        events.append(TimelineEvent(
            date=str(e.get("date", "")).strip()[:60],
            title=title[:180],
            description=str(e.get("description", "")).strip()[:600],
            significance=(str(e.get("significance")).strip()[:400] or None) if e.get("significance") else None,
        ))
    out = TimelineOut(
        briefing_id=briefing_id,
        summary=str(data.get("summary", ""))[:2500],
        events=events,
        turning_points=[str(x)[:240] for x in (data.get("turning_points") or [])][:6],
        open_questions=[str(x)[:240] for x in (data.get("open_questions") or [])][:6],
        language=language,
        generated_at=datetime.now(timezone.utc).isoformat(),
    )
    await db.timelines.update_one(
        {"briefing_id": briefing_id, "language": language},
        {"$set": out.model_dump()},
        upsert=True,
    )
    return out


# ---------- VERIFICATION ----------
# Public, transparent criteria used to score a briefing:
VERIFY_CRITERIA_IT = [
    ("factuality", "Fattualità: quanto le affermazioni corrispondono a fatti verificabili"),
    ("source_traceability", "Tracciabilità delle fonti: se esistono documenti/report pubblici primari"),
    ("data_specificity", "Specificità di dati e numeri: date, cifre, luoghi verificabili"),
    ("independence", "Indipendenza: presenza di verifiche indipendenti convergenti"),
    ("recency", "Attualità: quanto sono recenti i dati citati"),
    ("bias_transparency", "Trasparenza del punto di vista: distinzione tra fatti e opinioni"),
    ("controversy_check", "Controversia: presenza di posizioni contrastanti serie e documentate"),
]
VERIFY_CRITERIA_EN = [
    ("factuality", "Factuality: how well claims match verifiable facts"),
    ("source_traceability", "Source traceability: whether primary public documents/reports exist"),
    ("data_specificity", "Data specificity: dates, figures, verifiable locations"),
    ("independence", "Independence: presence of convergent independent verifications"),
    ("recency", "Recency: how up-to-date the cited data is"),
    ("bias_transparency", "Bias transparency: separation of facts and opinions"),
    ("controversy_check", "Controversy: presence of serious, documented dissenting views"),
]


def _verdict_from_score(score: int, language: str) -> str:
    if language == "en":
        if score >= 80: return "Highly credible"
        if score >= 60: return "Credible with caveats"
        if score >= 40: return "Mixed evidence"
        if score >= 20: return "Weakly supported"
        return "Unverified"
    if score >= 80: return "Altamente credibile"
    if score >= 60: return "Credibile con riserve"
    if score >= 40: return "Prove contrastanti"
    if score >= 20: return "Debolmente supportata"
    return "Non verificata"


@router.post("/news/{briefing_id}/verify", response_model=VerifyOut)
async def verify(briefing_id: str, refresh: bool = False):
    doc = await db.briefings.find_one({"id": briefing_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Notizia non trovata")
    language = doc.get("language", "it")
    if not refresh:
        cached = await db.verifications.find_one({"briefing_id": briefing_id, "language": language}, {"_id": 0})
        if cached:
            return VerifyOut(**cached)
    criteria = VERIFY_CRITERIA_IT if language == "it" else VERIFY_CRITERIA_EN
    criteria_lines = "\n".join([f"- {k}: {desc}" for k, desc in criteria])
    lang_label = "italiano" if language == "it" else "English"
    prompt = f"""Sei un fact-checker rigoroso. Valuta la seguente notizia usando i 7 criteri qui sotto, con onestà (anche brutale). Non premiare il testo solo perché è ben scritto. Se non sai, ammettilo e dai un punteggio basso.

NOTIZIA:
Titolo: {doc.get('headline','')}
Riassunto: {doc.get('summary','')}
Fatti dichiarati: {doc.get('key_facts',[])}
{'Motivi reali (analisi precedente): ' + doc['real_reasons'] if doc.get('real_reasons') else ''}
{'Contesto: ' + doc['context'] if doc.get('context') else ''}
Fonti indicate: {doc.get('sources_hint',[])}

CRITERI (chiave: descrizione):
{criteria_lines}

Rispondi SOLO in {lang_label}. Rispondi con JSON valido nel seguente formato ESATTO:
{{
  "criteria": [
    {{"key": "factuality", "score": 0-100, "rationale": "1-2 frasi concrete"}},
    ...ripeti per ognuno dei 7 criteri, stessi 'key' esatti...
  ],
  "flagged_claims": ["affermazione problematica 1", "..."],
  "corroborating_sources": ["tipologia di fonte primaria che confermerebbe (es: rapporto ONU 2024)"],
  "contradicting_sources": ["tipologia di fonte che potrebbe contraddire"],
  "method_notes": "1-2 frasi che spiegano come hai ragionato e i tuoi limiti (es: non hai accesso a fonti in tempo reale)"
}}
Solo JSON, nessun testo fuori."""
    session = new_session(f"verify-{briefing_id}")
    data = await llm_json(session, sys_for(language), prompt)
    parsed = []
    scores = []
    by_key = {c["key"]: c for c in (data.get("criteria") or []) if isinstance(c, dict) and c.get("key")}
    for k, desc in criteria:
        c = by_key.get(k, {"key": k, "score": 0, "rationale": ""})
        try:
            s = int(c.get("score", 0))
        except Exception:
            s = 0
        s = max(0, min(100, s))
        parsed.append(VerifyCriterion(key=k, score=s, rationale=str(c.get("rationale", ""))[:400]))
        scores.append(s)
    overall = round(sum(scores) / len(scores)) if scores else 0
    out = VerifyOut(
        briefing_id=briefing_id,
        overall_score=overall,
        verdict=_verdict_from_score(overall, language),
        criteria=parsed,
        flagged_claims=[str(x)[:220] for x in (data.get("flagged_claims") or [])][:10],
        corroborating_sources=[str(x)[:220] for x in (data.get("corroborating_sources") or [])][:10],
        contradicting_sources=[str(x)[:220] for x in (data.get("contradicting_sources") or [])][:10],
        method_notes=str(data.get("method_notes", ""))[:600],
        language=language,
        generated_at=datetime.now(timezone.utc).isoformat(),
    )
    await db.verifications.update_one(
        {"briefing_id": briefing_id, "language": language},
        {"$set": out.model_dump()},
        upsert=True,
    )
    return out


@router.get("/news/{briefing_id}/verify", response_model=VerifyOut)
async def get_verify_cached(briefing_id: str):
    doc = await db.briefings.find_one({"id": briefing_id}, {"_id": 0, "language": 1})
    if not doc:
        raise HTTPException(status_code=404, detail="Notizia non trovata")
    cached = await db.verifications.find_one({"briefing_id": briefing_id, "language": doc.get("language", "it")}, {"_id": 0})
    if not cached:
        raise HTTPException(status_code=404, detail="Verifica non ancora eseguita")
    return VerifyOut(**cached)


@router.post("/news/verify/scores")
async def verify_scores(inp: VerifyScoresIn):
    """Punteggi già calcolati per un elenco di notizie, in una sola query.

    La lista notizie chiedeva il punteggio con una GET per articolo: sei richieste
    per pagina, quasi tutte con esito 404 perché la verifica non era ancora stata
    lanciata. Qui si risponde con una sola andata e ritorno e senza errori.
    """
    ids = [i for i in dict.fromkeys(inp.ids) if isinstance(i, str)][:50]
    if not ids:
        return {"scores": {}}
    docs = await db.verifications.find(
        {"briefing_id": {"$in": ids}},
        {"_id": 0, "briefing_id": 1, "overall_score": 1, "verdict": 1, "language": 1},
    ).to_list(len(ids) * 2)
    scores = {}
    for d in docs:
        # se esistono più lingue per la stessa notizia va bene la prima: il punteggio
        # valuta i fatti, non la traduzione
        scores.setdefault(d["briefing_id"], {"score": d.get("overall_score", 0), "verdict": d.get("verdict", "")})
    return {"scores": scores}


@router.get("/verify/criteria")
async def verify_criteria(language: str = "it"):
    criteria = VERIFY_CRITERIA_IT if language == "it" else VERIFY_CRITERIA_EN
    return {"language": language, "criteria": [{"key": k, "description": d} for k, d in criteria]}
