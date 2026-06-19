# All-in-one image for HuggingFace Spaces (Docker SDK).
#
# Spaces give one container and one public port, so this runs the whole stack
# (action server, dialogue engine, support relay) behind serve.py's same-origin
# proxy on $PORT (7860). Everything's on localhost in here, so the plain
# endpoints.yml (localhost:5055) and the relay's localhost default already fit.
#
# docker-compose uses the per-service Dockerfile.rasa/.actions/.support images;
# Spaces picks up this root Dockerfile automatically.
FROM rasa/rasa:3.6.20-full

# everything as root — fine for a demo Space
USER root
WORKDIR /app

# requests for the action server, flask + flask-cors for the relay; rasa/rasa-sdk
# already in the base image
RUN pip install --no-cache-dir requests flask flask-cors

# spaCy model the DIET pipeline tokenises with
RUN python -m spacy download en_core_web_md

# explicit copies so .env / models never leak into the image — secrets arrive at
# runtime as Space secrets
COPY config.yml domain.yml endpoints.yml credentials.yml serve.py ./
COPY data/ ./data/
COPY actions/ ./actions/
COPY support/ ./support/
COPY frontend/ ./frontend/

# train at build time so the container boots ready
RUN rasa train --fixed-model-name eco-travel-advisor

# HF routes external HTTPS here (matches app_port in the Space README); serve.py reads $PORT
ENV PORT=7860
EXPOSE 7860

# base entrypoint is `rasa` — override it with the supervisor
ENTRYPOINT []
CMD ["python", "serve.py"]
