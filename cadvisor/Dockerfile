FROM python:3.14-alpine

COPY exporter.py /exporter.py

HEALTHCHECK --interval=30s --start-period=30s --start-interval=2s --timeout=6s \
  CMD wget --quiet --tries=1 --output-document=/dev/null http://127.0.0.1:8080/healthz || exit 1

CMD ["python3", "-I", "/exporter.py"]
