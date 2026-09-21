FROM python:3.14-slim
RUN useradd --uid 10001 --create-home wolfie
WORKDIR /app
COPY --chown=wolfie:wolfie wolfie ./wolfie
COPY --chown=wolfie:wolfie events ./events
COPY --chown=wolfie:wolfie knowledge ./knowledge
RUN mkdir -p /app/state && chown wolfie:wolfie /app/state
USER wolfie
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["python", "-m", "wolfie", "run"]
