# Risk: deterministic, no LLM (auxin_runtime.risk). Build from the repo root after the base image:
#   docker build -f agents/risk/Dockerfile -t auxin-risk .
ARG BASE_IMAGE=auxin-agent-base:latest
FROM ${BASE_IMAGE}

# Owned by root: the limits and the procedure are read-only for the service.
USER root
COPY agents/risk/agent.yaml agents/risk/PROCEDURE.md /agent/
COPY org/rules/portfolio-rules.yaml /agent/portfolio-rules.yaml
USER agent

CMD ["serve"]
