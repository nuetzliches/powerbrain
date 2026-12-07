FROM python:3.12-slim

WORKDIR /app

COPY mcp-server/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# BM25 vocabulary for the multivector retrieval (shared/multivector.py),
# baked in so the first search does not download it at runtime.
ENV FASTEMBED_CACHE_PATH=/opt/fastembed
RUN python -c "from fastembed import SparseTextEmbedding; SparseTextEmbedding('Qdrant/bm25', cache_dir='/opt/fastembed')"

COPY shared/ /app/shared/
COPY mcp-server/*.py ./
COPY init-db/ /app/init-db/

ENV MCP_PUBLIC_URL=https://mcp.nuetzliche.it/powerbrain

EXPOSE 8080

CMD ["python", "server.py"]
