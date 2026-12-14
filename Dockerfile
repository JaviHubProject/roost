FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app \
    ROOST_HOME=/roost

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-compile -r requirements.txt

# El código se copia tal cual (sin compilar ni empaquetar): lo que ves en el repo es lo que se ejecuta.
COPY roost ./roost
COPY examples ./examples

RUN mkdir -p /roost/config /roost/data
WORKDIR /roost
USER 1000:1000

ENTRYPOINT ["python", "-m", "roost"]
CMD ["--help"]
