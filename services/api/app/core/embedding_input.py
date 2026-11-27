"""Application limits for text sent to the Gemini embedding model."""

# Leave headroom under the provider's token limit. UTF-8 bytes are an
# application budget and do not measure Gemini tokens.
MAX_FORMATTED_EMBEDDING_BYTES = 4096
DOCUMENT_EMBEDDING_PREFIX = "title: none | text: "
QUERY_EMBEDDING_PREFIX = "task: search result | query: "
MAX_DOCUMENT_CHUNK_BYTES = (
    MAX_FORMATTED_EMBEDDING_BYTES - len(DOCUMENT_EMBEDDING_PREFIX.encode("utf-8"))
)
