FROM python:3.12-alpine
RUN apk add --no-cache tzdata
WORKDIR /app
COPY dwstatus.py /app/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 1000:1000
EXPOSE 8087
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD wget -qO- http://127.0.0.1:8087/healthz >/dev/null || exit 1
CMD ["python", "dwstatus.py"]
