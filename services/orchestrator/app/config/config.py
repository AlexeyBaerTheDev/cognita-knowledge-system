import os
from dotenv import load_dotenv

load_dotenv()

def get_database_url(): return os.getenv("DATABASE_URL")
def get_redis_url(): return os.getenv("REDIS_URL")
def get_ollama_url(): return os.getenv("OLLAMA_URL")
def get_embedding_model(): return os.getenv("EMBEDDING_MODEL")
def get_llm_model(): return os.getenv("LLM_MODEL")
def get_upload_dir(): return os.getenv("UPLOAD_DIR", "/data/uploads")

def get_min_relevance_score() -> float:
    raw = os.getenv("MIN_RELEVANCE_SCORE", "0.30")
    try:
        value = float(raw)
    except ValueError as ex:
        raise RuntimeError("MIN_RELEVANCE_SCORE must be a number") from ex

    if not 0 <= value <= 1:
        raise RuntimeError("MIN_RELEVANCE_SCORE must be between 0 and 1")

    return value
