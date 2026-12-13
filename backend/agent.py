"""
Core Agent: agent.py
Deskripsi:
  Orkestrator AI Chatbot multi-sumber berbasis LangChain + LangGraph.
  Graph: plan -> docs -> execute -> judge -> replan -> ... -> finalize
    - plan     : planner (structured output Pydantic) memilih sumber data, SQL, dan doc_query.
    - docs     : retriever Chroma (LangChain) top-k, sitasi dokumen.
    - execute  : tool LangChain `query_data_source` (guardrail SELECT-only + allowlist);
                 budget percobaan per sumber di-enforce kode Python (bukan dipercaya dari LLM).
    - judge    : LLM ringan menilai apakah hasil sudah cukup; jika belum -> replan.
    - finalize : sintesis jawaban + grafik Plotly, atau jawaban jujur "tidak ditemukan".
  Penanganan error LLM terpusat (kuota habis -> pesan ramah, data parsial tetap tampil).
"""

import json
import re
from typing import Dict, Any, List, Optional, TypedDict
from dotenv import load_dotenv

from langgraph.graph import StateGraph, START, END

# LLM client terpusat (klasifikasi error kuota/konteks, pesan ramah, trim konteks)
from backend.llm_client import (
    get_client,
    friendly_error_message,
    trim_context,
    LLMError,
    QuotaExhaustedError,
    ContextTooLongError,
)

# Komponen LangChain: LLM + fallback model, tools, retriever, skema structured output
from backend.lc_components import (
    Plan,
    Judgement,
    build_llm,
    build_structured_llm,
    invoke_llm,
    query_data_source,
    retrieve_documents,
    has_api_key,
)
from mcp_servers.source_registry import get_all_schemas_text

# Memori percakapan (checkpoint postgres manual)
from backend import chat_store

load_dotenv()

MAX_ROUNDS = 3                # jumlah ronde eksekusi maksimal per pertanyaan
MAX_ATTEMPTS_PER_SOURCE = 3   # budget percobaan SQL per sumber
MAX_STEPS_PER_ROUND = 3


# Kompatibilitas: main.py /api/test-agent mengimpor `client` dari modul ini.
def __getattr__(name):
    if name == "client":
        return get_client()
    raise AttributeError(name)


# ============================================================
# Prompt Planning & Judge
# ============================================================

def get_plan_prompt(user_query: str, history_text: str = "",
                    feedback: str = "") -> str:
    """Prompt Tahap 1: rencana multi-sumber (SQL per sumber + pencarian dokumen)."""
    schemas = get_all_schemas_text()
    history_block = ""
    if history_text:
        history_block = f"""
RIWAYAT PERCAKAPAN SEBELUMNYA (untuk memahami kata rujukan seperti "tersebut", "itu", "tadi"):
{history_text}

PENTING: Jika pertanyaan user mengandung kata rujukan, resolve rujukannya dari riwayat
dan tulis query yang SELF-CONTAINED (lengkap tanpa bergantung konteks luar).
"""
    feedback_block = ""
    if feedback:
        feedback_block = f"""
PERCOBAAN SEBELUMNYA GAGAL / BELUM CUKUP. Umpan balik:
{feedback}
Susun query PERBAIKAN (perbaiki filter/nilai kolom/agregasi) atau PINDAH ke sumber lain
yang skemanya lebih cocok. Jangan ulangi query yang sama persis.
"""
    return f"""Kamu adalah Query Planner untuk AI Analytics Chatbot multi-sumber.
Tugasmu: menganalisis pertanyaan pengguna dan memilih SUMBER DATA yang paling cocok,
lalu menyusun rencana eksekusi.

SUMBER DATA YANG TERSEDIA (skema hasil inspeksi otomatis):
{schemas}

DOKUMEN YANG TERSEDIA (untuk SOP/kebijakan/insiden, dicari via RAG):
- SOP_Penanganan_Transaksi_Gagal.pdf (Alur eskalasi L1/L2, penanganan status PENDING > 15 mnt, tabel kode error)
- Kebijakan_Refund_dan_Chargeback.docx (Batas waktu refund: VA 1x24 jam, E-Wallet real-time, Kartu Kredit 7-14 hari)
- Laporan_Insiden_BCA_VA_Oktober_2024.txt (Insiden SEV-1 pada 15-20 Okt 2024: migrasi switch gateway BCA v4.0 timeout)
{history_block}{feedback_block}
PERTANYAAN PENGGUNA: "{user_query}"

KEMBALIKAN HANYA JSON DENGAN FORMAT BERIKUT (TANPA TEKS LAIN):
{{
  "intent": "SQL_ANALYTICS" | "DOCUMENT_RAG" | "HYBRID_INVESTIGATION" | "GENERAL",
  "steps": [
    {{"source": "nama_sumber", "sql_query": "SELECT ..."}}
  ],
  "doc_query": "kata kunci pencarian dokumen (atau null jika tidak butuh dokumen)"
}}

ATURAN:
- "source" HARUS salah satu nama sumber yang terdaftar di atas (mis. "postgres").
- Pilih sumber yang kolomnya paling cocok dengan pertanyaan; boleh lebih dari satu step.
- Gunakan HANYA perintah SELECT (atau WITH ... SELECT). Dialect PostgreSQL-compatible.
- Untuk rentang tanggal: timestamp >= 'YYYY-MM-DD' AND timestamp <= 'YYYY-MM-DD 23:59:59'.
- Success rate: COUNT(*) FILTER (WHERE status = 'SUCCESS') * 100.0 / COUNT(*).
- Gunakan nilai kolom PERSIS seperti contoh nilai di skema (mis. 'VIRTUAL_ACCOUNT', bukan 'VA').
- Jika pertanyaan tidak butuh data (sapaan/umum), intent GENERAL dengan steps [] dan doc_query null.
- Jika data yang diminta TIDAK ADA di sumber mana pun, tetap pilih sumber terdekat;
  sistem akan mencoba dan melaporkan dengan jujur jika tidak ditemukan.
"""


def get_judge_prompt(user_query: str, results_text: str) -> str:
    """Prompt judge ringan: apakah hasil sudah cukup menjawab pertanyaan?"""
    return f"""Kamu adalah penilai hasil query untuk chatbot analitik.
PERTANYAAN USER: "{user_query}"

HASIL DATA YANG DIDAPAT:
{results_text}

Apakah data di atas SUDAH CUKUP untuk menjawab pertanyaan user secara faktual?
KEMBALIKAN HANYA JSON: {{"sufficient": true/false, "reason": "alasan singkat", "hint": "saran perbaikan query jika false, atau null"}}
Jangan minta data tambahan yang tidak diminta user. Jika angka utama yang diminta sudah ada, jawab true.
"""


def parse_json_response(text: str, default: Dict[str, Any]) -> Dict[str, Any]:
    """Ekstrak JSON dari respons LLM (toleran terhadap markdown fence)."""
    try:
        m = re.search(r"\{.*\}", (text or "").strip(), re.DOTALL)
        if m:
            return json.loads(m.group(0))
    except Exception:
        pass
    return default


# ============================================================
# Visualisasi (heuristik, tanpa LLM)
# ============================================================

def detect_chart_need(sql_data: List[Dict[str, Any]], user_query: str) -> Optional[Dict[str, Any]]:
    """Mendeteksi apakah data hasil query cocok divisualisasikan menjadi grafik Plotly."""
    if not sql_data or len(sql_data) < 2:
        return None

    first_row = sql_data[0]
    category_col = None
    numeric_col = None
    for k, v in first_row.items():
        if isinstance(v, (int, float)) and numeric_col is None:
            numeric_col = k
        elif isinstance(v, str) and category_col is None:
            category_col = k
    if not category_col or not numeric_col:
        return None

    query_lower = user_query.lower()
    chart_type = "bar"
    if any(w in query_lower for w in ["tren", "trend", "harian", "bulanan", "perkembangan"]):
        chart_type = "line"
    elif any(w in query_lower for w in ["proporsi", "persentase", "distribusi", "komposisi"]):
        chart_type = "pie"

    return {
        "type": chart_type,
        "x": [str(row[category_col]) for row in sql_data[:15]],
        "y": [float(row[numeric_col]) for row in sql_data[:15]],
        "x_label": category_col.replace("_", " ").title(),
        "y_label": numeric_col.replace("_", " ").title(),
        "title": f"Grafik Analisis: {numeric_col.replace('_', ' ').title()} berdasarkan {category_col.replace('_', ' ').title()}",
    }


# ============================================================
# Helper jawaban deterministik (tanpa LLM, anti-halusinasi)
# ============================================================

def render_data_fallback(sql_data: Optional[List[Dict[str, Any]]],
                         cited_documents: List[Dict[str, Any]],
                         sources_used: List[str]) -> str:
    """Render data yang sudah diambil menjadi markdown tanpa LLM."""
    parts = []
    if sql_data:
        src_label = ", ".join(sources_used) if sources_used else "database"
        parts.append(f"### 📊 Hasil Analisis Data\n\nBerdasarkan kueri ke {src_label}:\n")
        headers = list(sql_data[0].keys())
        parts.append("| " + " | ".join(h.replace("_", " ").title() for h in headers) + " |")
        parts.append("| " + " | ".join(["---"] * len(headers)) + " |")
        for row in sql_data[:10]:
            parts.append("| " + " | ".join(str(row.get(h, "")) for h in headers) + " |")
        if len(sql_data) > 10:
            parts.append(f"\n*(Menampilkan 10 dari {len(sql_data)} baris)*")
    if cited_documents:
        parts.append("\n### 📄 Referensi Dokumen\n")
        for d in cited_documents:
            parts.append(f"- **{d.get('source')}** ({d.get('reference')}): {d.get('snippet')}")
    return "\n".join(parts)


def render_not_found(attempt_log: List[Dict[str, Any]]) -> str:
    """Jawaban jujur saat semua budget percobaan habis tanpa hasil."""
    lines = [
        "### 🔍 Data Tidak Ditemukan\n",
        "Saya sudah mencoba mencari data yang Anda minta di sumber yang tersedia, "
        "namun tidak menemukan hasil yang relevan. **Saya tidak akan mengarang angka.**\n",
        "**Percobaan yang sudah dilakukan:**",
    ]
    for a in attempt_log:
        status = "error" if a.get("error") else f"{a.get('row_count', 0)} baris"
        sql_short = str(a.get("sql", ""))[:120]
        lines.append(f"- Sumber `{a.get('source')}`: {status} — `{sql_short}`")
        if a.get("error"):
            lines.append(f"  - Keterangan: {str(a['error'])[:160]}")
    lines.append(
        "\n**Saran:** periksa apakah data tersebut memang ada di sumber yang terdaftar, "
        "atau ubah kata kunci/rentang waktu pertanyaan Anda."
    )
    return "\n".join(lines)


def empty_result(intent: str = "GENERAL", answer: str = "", **extra) -> Dict[str, Any]:
    base = {
        "answer": answer,
        "intent": intent,
        "executed_sql": None,
        "sql_data": None,
        "chart_config": None,
        "cited_documents": [],
        "sources_used": [],
        "attempts": [],
    }
    base.update(extra)
    return base


def _collect_docs(doc_query: str, cited_documents: List[Dict[str, Any]]) -> str:
    """Jalankan RAG 1x, kumpulkan sitasi, return teks konteks dokumen."""
    ctx = ""
    results = retrieve_documents(doc_query)
    valid = [d for d in results if d.get("source") not in ("Error", "Unknown")]
    if valid:
        ctx += "\nREFERENSI DOKUMEN RELEVAN:\n"
        for d in valid:
            ref_raw = str(d.get("reference", "General"))
            ref_label = f"Halaman {ref_raw}" if ref_raw.isdigit() else ref_raw
            cited_documents.append({
                "source": str(d.get("source", "Unknown")),
                "reference": ref_label,
                "snippet": str(d.get("content", ""))[:180] + "...",
            })
            ctx += f"- [Dokumen: {d.get('source')} | {ref_label}]:\n  {d.get('content')}\n"
    return ctx


# ============================================================
# Agent Utama (LangGraph)
# ============================================================

class AgentState(TypedDict, total=False):
    user_message: str
    history_text: str
    intent: str
    steps: List[Dict[str, Any]]
    doc_query: Optional[str]
    feedback: str
    round_no: int
    attempts_counter: Dict[str, int]
    attempt_log: List[Dict[str, Any]]
    executed_sql: Optional[str]
    sql_data: Optional[List[Dict[str, Any]]]
    cited_documents: List[Dict[str, Any]]
    sources_used: List[str]
    data_context: str
    doc_attempted: bool
    got_useful_data: bool
    round_results_text: str
    round_any_success: bool
    stop: bool
    result: Dict[str, Any]


def _msg_text(msg) -> str:
    """Ambil teks dari AIMessage (content bisa str atau list of parts)."""
    content = getattr(msg, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
    return str(content)


def _msg_truncated(msg) -> bool:
    meta = getattr(msg, "response_metadata", None) or {}
    return "MAX_TOKENS" in str(meta.get("finish_reason", ""))


def plan_node(state: AgentState) -> Dict[str, Any]:
    """Tahap 1: planner (structured output Pydantic) -> intent, steps, doc_query."""
    plan = invoke_llm(
        build_structured_llm(Plan, temperature=0.1),
        get_plan_prompt(state["user_message"], state["history_text"]),
        default=None,
    )
    if plan is None:
        return {"intent": "GENERAL", "steps": [], "doc_query": None}
    return {
        "intent": plan.intent,
        "steps": [s.model_dump() for s in plan.steps],
        "doc_query": plan.doc_query,
    }


def docs_node(state: AgentState) -> Dict[str, Any]:
    """RAG 1x per pertanyaan (top-k retriever Chroma), kumpulkan sitasi."""
    doc_query = state.get("doc_query")
    if not doc_query or state.get("doc_attempted"):
        return {}
    cited = list(state["cited_documents"])
    used = list(state["sources_used"])
    context = state["data_context"]
    doc_ctx = _collect_docs(doc_query, cited)
    if doc_ctx:
        context += doc_ctx
        if "knowledge_base" not in used:
            used.append("knowledge_base")
    return {
        "doc_attempted": True,
        "cited_documents": cited,
        "sources_used": used,
        "data_context": context,
    }


def execute_node(state: AgentState) -> Dict[str, Any]:
    """Tahap 2: eksekusi SQL per sumber lewat tool LangChain; budget di-enforce kode Python."""
    attempts = dict(state["attempts_counter"])
    attempt_log = list(state["attempt_log"])
    used_sources = list(state["sources_used"])
    context = state["data_context"]
    sql_data = state.get("sql_data")
    executed_sql = state.get("executed_sql")
    got_useful = state.get("got_useful_data", False)
    round_text = ""
    round_success = False

    for step in (state.get("steps") or [])[:MAX_STEPS_PER_ROUND]:
        source = str(step.get("source", "postgres")).strip() or "postgres"
        sql = str(step.get("sql_query", "")).strip()
        if not sql:
            continue

        used = attempts.get(source, 0)
        if used >= MAX_ATTEMPTS_PER_SOURCE:
            continue  # budget sumber ini habis (di-enforce kode, bukan LLM)
        attempts[source] = used + 1

        res = query_data_source.invoke({"source_name": source, "sql_query": sql})
        attempt_log.append({
            "source": source, "sql": sql,
            "row_count": res.get("row_count", 0),
            "error": res.get("error"),
        })
        executed_sql = sql

        if res.get("success") and res.get("data"):
            round_success = True
            got_useful = True
            if sql_data is None:
                sql_data = res["data"]
            if source not in used_sources:
                used_sources.append(source)
            snippet = json.dumps(res["data"][:20], default=str, indent=1)
            context += f"\nHASIL QUERY SQL (sumber: {source}):\n{snippet}\n"
            round_text += f"[{source}] {res.get('row_count')} baris:\n{snippet[:1500]}\n"
        else:
            err = res.get("error") or "0 baris (data kosong)"
            context += f"\nPERCOBAAN GAGAL (sumber: {source}): {err}\n"
            round_text += f"[{source}] GAGAL: {err}\n"

    return {
        "attempts_counter": attempts,
        "attempt_log": attempt_log,
        "sources_used": used_sources,
        "data_context": context,
        "sql_data": sql_data,
        "executed_sql": executed_sql,
        "got_useful_data": got_useful,
        "round_results_text": round_text,
        "round_any_success": round_success,
    }


def judge_node(state: AgentState) -> Dict[str, Any]:
    """Judge ringan: apakah hasil sudah cukup menjawab? (hanya jika masih ada ronde tersisa)."""
    round_no = state["round_no"]
    if state["round_any_success"] and round_no < MAX_ROUNDS - 1:
        try:
            judgement = invoke_llm(
                build_structured_llm(Judgement, temperature=0.0),
                get_judge_prompt(state["user_message"], trim_context(state["round_results_text"], 6000)),
                default=Judgement(),
            ) or Judgement()
            if judgement.sufficient:
                return {"stop": True}
            return {"feedback": f"{judgement.reason} {judgement.hint or ''}".strip()}
        except LLMError:
            return {"stop": True}  # judge gagal (kuota dll) -> pakai data yang ada
    if state["round_any_success"]:
        return {"stop": True}
    return {"feedback": state["round_results_text"][:1500]}


def replan_node(state: AgentState) -> Dict[str, Any]:
    """Susun rencana perbaikan untuk ronde berikutnya (sumber yang budget-nya habis dibuang)."""
    attempts = state["attempts_counter"]
    exhausted = [s for s, n in attempts.items() if n >= MAX_ATTEMPTS_PER_SOURCE]
    fb = state.get("feedback", "")
    if exhausted:
        fb += f"\nSumber berikut SUDAH HABIS budget percobaannya, JANGAN dipakai lagi: {', '.join(exhausted)}."
    try:
        replan = invoke_llm(
            build_structured_llm(Plan, temperature=0.2),
            get_plan_prompt(state["user_message"], state["history_text"], feedback=fb),
            default=None,
        )
    except LLMError:
        return {"stop": True}

    steps = []
    doc_query = state.get("doc_query")
    if replan is not None:
        steps = [
            s.model_dump() for s in replan.steps
            if attempts.get(s.source.strip(), 0) < MAX_ATTEMPTS_PER_SOURCE
        ]
        if replan.doc_query and not state.get("doc_attempted"):
            doc_query = replan.doc_query
    return {"steps": steps, "doc_query": doc_query, "round_no": state["round_no"] + 1}


def finalize_node(state: AgentState) -> Dict[str, Any]:
    """Tahap 3: jawaban jujur jika tidak ada data, atau sintesis LLM + grafik."""
    user_message = state["user_message"]
    intent = state.get("intent", "GENERAL")
    sql_data = state.get("sql_data")
    cited_documents = state["cited_documents"]
    sources_used = state["sources_used"]
    attempt_log = state["attempt_log"]
    executed_sql = state.get("executed_sql")
    data_context = state["data_context"]

    needs_data = intent in ("SQL_ANALYTICS", "HYBRID_INVESTIGATION", "DOCUMENT_RAG")
    if needs_data and not state.get("got_useful_data") and not cited_documents:
        return {"result": empty_result(
            "NOT_FOUND",
            render_not_found(attempt_log),
            executed_sql=executed_sql,
            attempts=attempt_log,
            sources_used=sources_used,
        )}

    history_text = state["history_text"]
    history_synth = f"\nRIWAYAT SINGKAT:\n{history_text}\n" if history_text else ""
    context_trimmed = trim_context(data_context)
    synthesis_prompt = f"""Kamu adalah Data Analytics & Investigation Assistant di perusahaan pembayaran digital.
Pertanyaan Pengguna: "{user_message}"
{history_synth}
Konteks Data yang Berhasil Diambil dari Sistem:
{context_trimmed if context_trimmed else "Tidak ada data eksternal yang dibutuhkan untuk pertanyaan umum ini."}

INSTRUKSI JAWABAN:
1. Jawab pertanyaan pengguna secara akurat, lugas, dan profesional dalam Bahasa Indonesia.
2. Gunakan angka-angka riil dari HASIL QUERY SQL di atas. JANGAN MENGARANG ANGKA!
3. Sebutkan sumber datanya (mis. "berdasarkan database transaksi" atau nama sumber file/sheet).
4. Jika merujuk ke dokumen, sebutkan nama dokumennya (misal: SOP_Penanganan_Transaksi_Gagal.pdf).
5. Jika pertanyaannya investigasi ('mengapa gagal naik'), hubungkan anomali angka dengan laporan insiden.
6. Jika ada PERCOBAAN GAGAL di konteks dan data tidak lengkap, katakan terus terang bagian mana yang tidak ditemukan.
7. Format jawaban dengan markdown rapi (bullet points, bold untuk angka penting).
"""
    synth_llm = build_llm(temperature=0.2)
    final_answer = ""
    try:
        msg = invoke_llm(synth_llm, synthesis_prompt)
        final_answer = _msg_text(msg) or "Analisis berhasil diselesaikan."
        if _msg_truncated(msg):
            final_answer += "\n\n*(Jawaban terpotong oleh batas token output model.)*"
    except ContextTooLongError:
        # Trim agresif lalu coba sekali lagi
        try:
            smaller_prompt = synthesis_prompt.replace(context_trimmed, trim_context(data_context, 8000))
            msg = invoke_llm(synth_llm, smaller_prompt)
            final_answer = _msg_text(msg) or "Analisis berhasil diselesaikan."
        except LLMError as e2:
            final_answer = friendly_error_message(e2) + "\n\n" + render_data_fallback(
                sql_data, cited_documents, sources_used)
    except LLMError as e:
        # Kuota habis / server sibuk: pesan RAMAH + data yang sudah diambil tetap tampil
        fallback_data = render_data_fallback(sql_data, cited_documents, sources_used)
        final_answer = friendly_error_message(e)
        if fallback_data:
            final_answer += "\n\n" + fallback_data
        if isinstance(e, QuotaExhaustedError):
            intent = "QUOTA_EXHAUSTED"

    chart_config = detect_chart_need(sql_data, user_message) if sql_data else None
    return {"result": {
        "answer": final_answer,
        "intent": intent,
        "executed_sql": executed_sql,
        "sql_data": sql_data,
        "chart_config": chart_config,
        "cited_documents": cited_documents,
        "sources_used": sources_used,
        "attempts": attempt_log,
    }}


def _after_execute(state: AgentState) -> str:
    # Tidak ada step yang bisa dijalankan (kosong / budget habis semua) -> selesai
    return "judge" if state.get("round_results_text") else "finalize"


def _after_judge(state: AgentState) -> str:
    if state.get("stop") or state["round_no"] >= MAX_ROUNDS - 1:
        return "finalize"
    return "replan"


def _after_replan(state: AgentState) -> str:
    return "finalize" if state.get("stop") else "docs"


def _build_graph():
    g = StateGraph(AgentState)
    g.add_node("plan", plan_node)
    g.add_node("docs", docs_node)
    g.add_node("execute", execute_node)
    g.add_node("judge", judge_node)
    g.add_node("replan", replan_node)
    g.add_node("finalize", finalize_node)

    g.add_edge(START, "plan")
    g.add_edge("plan", "docs")
    g.add_edge("docs", "execute")
    g.add_conditional_edges("execute", _after_execute, {"judge": "judge", "finalize": "finalize"})
    g.add_conditional_edges("judge", _after_judge, {"replan": "replan", "finalize": "finalize"})
    g.add_conditional_edges("replan", _after_replan, {"docs": "docs", "finalize": "finalize"})
    g.add_edge("finalize", END)
    return g.compile()


_GRAPH = None


def get_graph():
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = _build_graph()
    return _GRAPH


def run_agent_turn(user_message: str, session_id: Optional[str] = None) -> Dict[str, Any]:
    """Menjalankan graph LangGraph: plan -> docs -> execute loop (retry budget) -> finalize."""
    if not has_api_key():
        return empty_result(
            "CONFIG_ERROR",
            "⚠️ **Kunci API Gemini belum diatur.**\n\nSilakan buka file `.env` di folder proyek, "
            "lalu masukkan kunci API Anda pada baris `GEMINI_API_KEY=...`.",
        )

    # Muat riwayat percakapan (aman jika PostgreSQL mati -> [])
    history_msgs = chat_store.load_recent(session_id) if session_id else []
    history_text = chat_store.format_history_for_prompt(history_msgs)

    initial_state: AgentState = {
        "user_message": user_message,
        "history_text": history_text,
        "intent": "GENERAL",
        "steps": [],
        "doc_query": None,
        "feedback": "",
        "round_no": 0,
        "attempts_counter": {},
        "attempt_log": [],
        "executed_sql": None,
        "sql_data": None,
        "cited_documents": [],
        "sources_used": [],
        "data_context": "",
        "doc_attempted": False,
        "got_useful_data": False,
        "round_results_text": "",
        "round_any_success": False,
        "stop": False,
    }

    try:
        final_state = get_graph().invoke(initial_state)
        result = final_state["result"]

    except LLMError as e:
        answer = friendly_error_message(e)
        result = empty_result(
            "QUOTA_EXHAUSTED" if isinstance(e, QuotaExhaustedError) else "ERROR",
            answer,
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        result = empty_result("ERROR", f"Terjadi kendala saat memproses analisis: {e}")

    # Simpan giliran percakapan (no-op jika PostgreSQL mati)
    if session_id:
        chat_store.save_turn(
            session_id, user_message, result.get("answer", ""),
            metadata={
                "intent": result.get("intent"),
                "executed_sql": result.get("executed_sql"),
                "sources_used": result.get("sources_used"),
                "cited_documents": result.get("cited_documents"),
            },
        )
    return result
