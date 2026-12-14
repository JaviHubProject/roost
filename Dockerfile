# Imagen base fijada por digest (índice multiarquitectura de python:3.12-slim).
# Dependabot propone las actualizaciones; ver docs/instalacion.md, "Actualizar".
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app \
    ROOST_HOME=/roost

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-compile --require-hashes -r requirements.txt

# El código se copia tal cual (sin compilar ni empaquetar): lo que ves en el repo es lo que se ejecuta.
COPY roost ./roost
COPY examples ./examples

RUN mkdir -p /roost/config /roost/data
WORKDIR /roost
USER 1000:1000

ENTRYPOINT ["python", "-m", "roost"]
CMD ["--help"]
