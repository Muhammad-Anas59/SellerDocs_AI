import os
import pickle
import time
import collections
import json
import faiss
import numpy as np
from pypdf import PdfReader
from docx import Document as DocxDocument
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_google_genai import GoogleGenerativeAIEmbeddings, ChatGoogleGenerativeAI
from tenacity import retry, wait_exponential, stop_after_attempt, retry_if_exception_type
from google.genai.errors import ClientError

INDEX_DIR = "faiss_indexes"
EMBEDDING_DIM = 3072  # gemini-embedding-001 default output size
EMBED_BATCH_SIZE = 10  # chunks per API call
TPM_LIMIT = 30000       # your project's actual embedding TPM ceiling
TPM_SAFETY_MARGIN = 0.6 # stay under 80% of the limit to leave headroom
RATE_LIMIT_STATE_FILE = "faiss_indexes/.tpm_state.json"

def _estimate_tokens(text):
    # Rough approximation: ~4 characters per token for English text
    return max(1, len(text) // 4)


class _TokenRateLimiter:
    """Tracks tokens sent in the last 60 seconds, persisted to disk so
    Flask's debug-mode auto-reloads don't reset the tracking to zero."""

    def __init__(self, tpm_limit, safety_margin):
        self.limit = tpm_limit * safety_margin
        self.window = collections.deque(self._load())

    def _load(self):
        if os.path.exists(RATE_LIMIT_STATE_FILE):
            try:
                with open(RATE_LIMIT_STATE_FILE, "r") as f:
                    raw = json.load(f)
                now = time.time()
                return [(t, n) for t, n in raw if now - t <= 60]
            except (json.JSONDecodeError, ValueError):
                return []
        return []

    def _save(self):
        os.makedirs(os.path.dirname(RATE_LIMIT_STATE_FILE), exist_ok=True)
        with open(RATE_LIMIT_STATE_FILE, "w") as f:
            json.dump(list(self.window), f)

    def wait_for_capacity(self, tokens_needed):
        while True:
            now = time.time()
            while self.window and now - self.window[0][0] > 60:
                self.window.popleft()

            used = sum(t for _, t in self.window)
            if used + tokens_needed <= self.limit:
                self.window.append((now, tokens_needed))
                self._save()
                return

            oldest_time = self.window[0][0]
            sleep_time = max(60 - (now - oldest_time) + 1, 1)
            time.sleep(sleep_time)


_rate_limiter = _TokenRateLimiter(TPM_LIMIT, TPM_SAFETY_MARGIN)


def extract_text(filepath):
    ext = filepath.rsplit(".", 1)[-1].lower()

    if ext == "pdf":
        reader = PdfReader(filepath)
        return "\n".join(page.extract_text() or "" for page in reader.pages)

    if ext == "docx":
        doc = DocxDocument(filepath)
        return "\n".join(p.text for p in doc.paragraphs)

    if ext == "txt":
        with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()

    raise ValueError(f"Unsupported file type: {ext}")


def chunk_text(text, chunk_size=1500, chunk_overlap=200):
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        separators=["\n\n", "\n", ". ", " ", ""],
    )
    return splitter.split_text(text)


def get_embeddings_model(api_key):
    return GoogleGenerativeAIEmbeddings(
        model="models/gemini-embedding-001",
        google_api_key=api_key,
    )


@retry(
    retry=retry_if_exception_type(ClientError),
    wait=wait_exponential(multiplier=2, min=4, max=60),
    stop=stop_after_attempt(5),
)
def _embed_batch(embeddings_model, batch):
    return embeddings_model.embed_documents(batch)


def _embed_all_chunks(embeddings_model, chunks):
    all_vectors = []
    for i in range(0, len(chunks), EMBED_BATCH_SIZE):
        batch = chunks[i : i + EMBED_BATCH_SIZE]
        batch_tokens = sum(_estimate_tokens(c) for c in batch)

        _rate_limiter.wait_for_capacity(batch_tokens)

        vectors = _embed_batch(embeddings_model, batch)
        all_vectors.extend(vectors)

    return all_vectors


def _load_or_create_index(kb):
    os.makedirs(INDEX_DIR, exist_ok=True)

    if os.path.exists(kb.index_path) and os.path.exists(kb.meta_path):
        index = faiss.read_index(kb.index_path)
        with open(kb.meta_path, "rb") as f:
            metadata = pickle.load(f)
    else:
        index = faiss.IndexFlatL2(EMBEDDING_DIM)
        metadata = []

    return index, metadata


def build_or_update_faiss_index(kb, chunks, filename, api_key, document_id):
    embeddings_model = get_embeddings_model(api_key)
    vectors = _embed_all_chunks(embeddings_model, chunks)

    index, metadata = _load_or_create_index(kb)

    vectors_np = np.array(vectors, dtype="float32")
    index.add(vectors_np)

    for chunk in chunks:
        metadata.append({"text": chunk, "filename": filename, "document_id": document_id})

    faiss.write_index(index, kb.index_path)
    with open(kb.meta_path, "wb") as f:
        pickle.dump(metadata, f)

def remove_document_from_index(kb, document_id, filename):
    """Rebuilds the KB's index excluding the given document's chunks.
    Uses index.reconstruct() to recover existing vectors instead of
    re-calling the embedding API, so this costs zero API requests."""
    if not os.path.exists(kb.index_path):
        return

    index, metadata = _load_or_create_index(kb)

    keep_vectors = []
    keep_metadata = []
    for i, entry in enumerate(metadata):
        belongs_to_removed = (
            entry.get("document_id") == document_id
            or (entry.get("document_id") is None and entry.get("filename") == filename)
        )
        if belongs_to_removed:
            continue
        keep_vectors.append(index.reconstruct(i))
        keep_metadata.append(entry)

    new_index = faiss.IndexFlatL2(EMBEDDING_DIM)
    if keep_vectors:
        new_index.add(np.array(keep_vectors, dtype="float32"))

    faiss.write_index(new_index, kb.index_path)
    with open(kb.meta_path, "wb") as f:
        pickle.dump(keep_metadata, f)


def search_similar_chunks(kb, query, api_key, k=8, per_file_cap=3):
    """Retrieves diverse chunks across documents, not just the single
    highest-scoring cluster, so cross-document questions have material
    from more than one source to work with."""
    if not os.path.exists(kb.index_path):
        return []

    embeddings_model = get_embeddings_model(api_key)

    _rate_limiter.wait_for_capacity(_estimate_tokens(query))
    query_vector = np.array([embeddings_model.embed_query(query)], dtype="float32")

    index, metadata = _load_or_create_index(kb)
    if index.ntotal == 0:
        return []

    # Pull more candidates than we need, so we have room to diversify
    candidate_k = min(k * 3, index.ntotal)
    distances, indices = index.search(query_vector, candidate_k)

    candidates = []
    for rank, idx in enumerate(indices[0]):
        if 0 <= idx < len(metadata):
            candidates.append({**metadata[idx], "_rank": rank})

    # Walk candidates in relevance order, but cap how many chunks
    # any single file can contribute, so other documents get a seat
    per_file_count = {}
    diversified = []
    for c in candidates:
        fname = c["filename"]
        if per_file_count.get(fname, 0) >= per_file_cap:
            continue
        diversified.append(c)
        per_file_count[fname] = per_file_count.get(fname, 0) + 1
        if len(diversified) >= k:
            break

    return diversified


@retry(
    retry=retry_if_exception_type(ClientError),
    wait=wait_exponential(multiplier=2, min=4, max=60),
    stop=stop_after_attempt(5),
)
def generate_answer(query, context_chunks, api_key, history=None):
    context_text = "\n\n---\n\n".join(
        f"[Source: {c['filename']}]\n{c['text']}" for c in context_chunks
    )

    source_files = sorted(set(c["filename"] for c in context_chunks))
    multi_doc = len(source_files) > 1

    history_text = ""
    if history:
        turns = []
        for msg in history:
            speaker = "Seller" if msg.role == "user" else "Assistant"
            turns.append(f"{speaker}: {msg.content}")
        history_text = "\n".join(turns) + "\n\n"

    comparison_instruction = ""
    if multi_doc:
        comparison_instruction = (
            "\n\nThe context below comes from multiple documents: "
            f"{', '.join(source_files)}. If the question involves comparing, "
            "reconciling, or checking consistency across these documents, "
            "explicitly point out where they agree, where they differ or "
            "conflict, and which document each fact comes from. Don't "
            "silently pick one source if they disagree — flag the "
            "discrepancy to the seller."
        )

    prompt = (
        "You are a document assistant for e-commerce sellers. Answer the "
        "question using ONLY the context below. Cite the source filename "
        "for each claim. If the answer isn't in the context, say so. "
        "Use the conversation so far to understand follow-up questions "
        "(e.g. 'what about X instead' refers back to the prior topic)."
        f"{comparison_instruction}\n\n"
        f"Context:\n{context_text}\n\n"
        f"Conversation so far:\n{history_text}"
        f"Seller: {query}\n\nAssistant:"
    )

    chat_model = ChatGoogleGenerativeAI(model="gemini-3.5-flash", google_api_key=api_key)
    response = chat_model.invoke(prompt)

    return _extract_text(response.content)


def _extract_text(content):
    if isinstance(content, str):
        return content

    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and "text" in block:
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)

    return str(content)
def run_eval_case(kb, eval_case, api_key):
    """Runs one evaluation question through the real pipeline and scores
    the result against what was expected."""
    chunks = search_similar_chunks(kb, eval_case.question, api_key)
    retrieved_filenames = sorted(set(c["filename"] for c in chunks))

    retrieval_hit = True
    if eval_case.expected_filename:
        retrieval_hit = eval_case.expected_filename in retrieved_filenames

    if chunks:
        answer = generate_answer(eval_case.question, chunks, api_key)
    else:
        answer = "No documents found in this knowledge base."

    keywords = []
    if eval_case.expected_keywords:
        keywords = [k.strip() for k in eval_case.expected_keywords.split(",") if k.strip()]

    answer_lower = answer.lower()
    keywords_found = sum(1 for kw in keywords if kw.lower() in answer_lower)

    return {
        "retrieved_filenames": retrieved_filenames,
        "retrieval_hit": retrieval_hit,
        "answer": answer,
        "keywords_found": keywords_found,
        "keywords_total": len(keywords),
    }