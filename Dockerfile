FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10001 arrayguard && useradd -m -u 10001 -g 10001 -s /usr/sbin/nologin arrayguard \
    && install -d -m 0700 -o 10001 -g 10001 /data /home/arrayguard/.ssh
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY arrayguard/ arrayguard/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/home/arrayguard
USER 10001:10001
EXPOSE 9108
ENTRYPOINT ["python", "-m", "arrayguard.service"]
CMD ["--config", "/config/hosts.yaml", "--state", "/data/state.db", "--bind", "0.0.0.0"]
