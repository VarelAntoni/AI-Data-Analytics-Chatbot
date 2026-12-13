"""
LangChain Components: lc_components.py
Deskripsi:
  Komponen LangChain yang dipakai agent (backend/agent.py):
  - build_llm()        : ChatGoogleGenerativeAI + fallback antar model Gemini.
  - invoke_llm()       : pemanggilan LLM dengan klasifikasi error (kuota / konteks / key).
  - query_data_source  : @tool eksekusi SQL read-only ke sumber mana pun (guardrail
                         seragam di source_registry.execute_query).
  - search_documents   : @tool pencarian semantik dokumen via Chroma retriever.
  - Plan / Judgement   : skema Pydantic untuk structured output planner & judge.
"""

import os
from typing import Any, Dict, List, Literal, Optional

from dotenv import load_dotenv
from pydantic import BaseModel, Field

from langchain_core.embeddings import Embeddings
from langchain_core.exceptions import OutputParserException
from langchain_core.tools import tool
from langchain_chroma import Chroma
from langchain_google_genai import ChatGoogleGenerativeAI

from backend import llm_client as _llm_client
from backend.llm_client import (
    CANDIDATE_MODELS,
    LLMError,
    classify_llm_error,
)
from mcp_servers.source_registry import execute_query
from mcp_servers.knowledge_server import (
    chroma_client,
    default_ef,
    index_knowledge_base,
    collection,
    RAG_TOP_K,
    RAG_MAX_DISTANCE,
)

load_dotenv()


# ============================================================
# Skema structured output
# ============================================================

class PlanStep(BaseModel):
    source: str = Field(description="Nama sumber data terdaftar, mis. 'postgres'.")
    sql_query: str = Field(description="Query SELECT read-only (dialect PostgreSQL-compatible).")


class Plan(BaseModel):
    intent: Literal["SQL_ANALYTICS", "DOCUMENT_RAG", "HYBRID_INVESTIGATION", "GENERAL"] = "GENERAL"
    steps: List[PlanStep] = Field(default_factory=list)
    doc_query: Optional[str] = Field(
        default=None, description="Kata kunci pencarian dokumen, atau null jika tidak perlu dokumen."
    )


class Judgement(BaseModel):
    sufficient: bool = True
    reason: str = ""
    hint: Optional[str] = None


# ============================================================
# LLM + fallback antar model
# ============================================================

def _api_key() -> str:
    load_dotenv(override=True)
    key = os.getenv("GEMINI_API_KEY", "").strip()
    return "" if key == "your_gemini_api_key_here" else key


def has_api_key() -> bool:
    return bool(_api_key())


def build_llm(temperature: float = 0.1):
    """Chat model Gemini dengan rantai fallback ke model cadangan (CANDIDATE_MODELS)."""
    key = _api_key()
    models = [
        ChatGoogleGenerativeAI(model=m, google_api_key=key, temperature=temperature, max_retries=1)
        for m in CANDIDATE_MODELS
    ]
    primary, backups = models[0], models[1:]
    return primary.with_fallbacks(backups) if backups else primary


def build_structured_llm(schema, temperature: float = 0.1):
    """Structured output (Pydantic) dengan fallback model, setara planner/judge JSON."""
    key = _api_key()
    runnables = [
        ChatGoogleGenerativeAI(
            model=m, google_api_key=key, temperature=temperature, max_retries=1
        ).with_structured_output(schema)
        for m in CANDIDATE_MODELS
    ]
    primary, backups = runnables[0], runnables[1:]
    return primary.with_fallbacks(backups) if backups else primary


_NO_DEFAULT = object()


def invoke_llm(runnable, prompt: str, default: Any = _NO_DEFAULT):
    """Jalankan runnable LangChain; ubah error mentah SDK menjadi LLMError bertipe.

    Jika `default` diberikan, kegagalan parsing structured output mengembalikan `default`
    (toleran seperti parser JSON sebelumnya). Status panggilan terakhir dicatat ke
    llm_client.last_llm_status untuk endpoint /api/health.
    """
    try:
        out = runnable.invoke(prompt)
        _llm_client.last_llm_status.update({"state": "ok", "detail": "langchain"})
        return out
    except OutputParserException:
        if default is not _NO_DEFAULT:
            return default
        raise
    except LLMError:
        raise
    except Exception as e:
        typed = classify_llm_error(e)
        state = {
            "QuotaExhaustedError": "quota_exhausted",
            "ContextTooLongError": "context_too_long",
            "InvalidKeyError": "invalid_key",
        }.get(type(typed).__name__, "error")
        _llm_client.last_llm_status.update({"state": state, "detail": str(e)[:200]})
        raise typed from e


# ============================================================
# Retriever dokumen (Chroma via LangChain)
# ============================================================

class _ChromaDefaultEmbeddings(Embeddings):
    """Adapter: embedding default ChromaDB (all-MiniLM-L6-v2, lokal) -> LangChain Embeddings."""

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        return [list(map(float, v)) for v in default_ef(texts)]

    def embed_query(self, text: str) -> List[float]:
        return list(map(float, default_ef([text])[0]))


_vectorstore: Optional[Chroma] = None


def get_vectorstore() -> Chroma:
    """Vector store LangChain di atas koleksi Chroma yang sama dengan indexer."""
    global _vectorstore
    if _vectorstore is None:
        _vectorstore = Chroma(
            client=chroma_client,
            collection_name=collection.name,
            embedding_function=_ChromaDefaultEmbeddings(),
        )
    return _vectorstore


def retrieve_documents(query: str) -> List[Dict[str, Any]]:
    """Top-k semantic search + buang chunk dengan jarak > RAG_MAX_DISTANCE."""
    try:
        if collection.count() == 0:
            index_knowledge_base()
        pairs = get_vectorstore().similarity_search_with_score(query, k=RAG_TOP_K)
    except Exception as e:
        return [{
            "content": f"Gagal melakukan pencarian dokumen: {e}",
            "source": "Error", "file_type": "None", "reference": "N/A",
            "relevance_distance": 1.0,
        }]

    results = []
    for doc, dist in pairs:
        if float(dist) > RAG_MAX_DISTANCE:
            continue
        meta = doc.metadata or {}
        results.append({
            "content": doc.page_content,
            "source": meta.get("source", "Unknown"),
            "file_type": meta.get("file_type", "Unknown"),
            "reference": meta.get("page") or meta.get("section") or "General",
            "relevance_distance": round(float(dist), 4),
            "extraction_method": meta.get("extraction_method", "native"),
        })
    return results


# ============================================================
# Tools LangChain
# ============================================================

@tool
def query_data_source(source_name: str, sql_query: str) -> dict:
    """Jalankan query SQL SELECT read-only ke sumber data terdaftar
    (postgres / csv / xlsx / json / gsheet). Dialect PostgreSQL-compatible
    (DuckDB untuk file). Guardrail allowlist + anti multi-statement berlaku di semua engine."""
    return execute_query(source_name, sql_query)


@tool
def search_documents(query: str) -> list:
    """Pencarian semantik pada dokumen SOP, kebijakan refund, dan laporan insiden."""
    return retrieve_documents(query)


TOOLS = [query_data_source, search_documents]
