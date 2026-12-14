# Imagen base fijada por digest (índice multiarquitectura de python:3.12-slim).
# Dependabot propone las actualizaciones; ver docs/instalacion.md, "Actualizar".
FROM python:3.15-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d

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
