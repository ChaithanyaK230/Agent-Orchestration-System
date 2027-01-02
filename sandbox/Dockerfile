# Runs code written by agents. Build it once, from the project folder:
#   docker build -t aos-sandbox sandbox
# The limits (no network, memory, time) are set by backend/app/tools/sandbox.py for each run.
FROM python:3.13-slim
COPY runner.py /runner.py
USER 65534:65534
WORKDIR /work
ENTRYPOINT ["python", "-I", "/runner.py"]
