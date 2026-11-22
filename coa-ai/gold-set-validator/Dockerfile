# The Validate via Gold Set worker: the Fargate task the ontology engine starts
# with ecs:RunTask (python -m coa_gold_set.worker). Build from the repo root:
#   docker build -f coa-ai/gold-set-validator/Dockerfile .
# Same base, digest pin and lock-constrained installs as coa-ai/workflow-agents/Dockerfile.
# arm64: Fargate runs it on Graviton, and it builds natively on arm64 hosts.
FROM --platform=linux/arm64 public.ecr.aws/amazonlinux/amazonlinux:2023-minimal@sha256:fe18d1ee02440b6480eb4a045be052e9aeaf9bf5029368f09d3425ddab2bfa0a

WORKDIR /app

# Corretto 21: the tier-1 consistency check runs owlready2's HermiT reasoner, as in
# the ontology engine. unzip + tar + gzip: the kiro-cli installer below.
RUN dnf upgrade -y --releasever=latest && \
    dnf install -y --releasever=latest python3.12 python3.12-pip java-21-amazon-corretto-headless \
        findutils shadow-utils unzip tar gzip && \
    ln -sf /usr/bin/python3.12 /usr/local/bin/python && \
    ln -sf /usr/bin/python3.12 /usr/local/bin/python3 && \
    ln -sf /usr/bin/pip3.12 /usr/local/bin/pip && \
    dnf clean all && rm -rf /var/cache/dnf

RUN useradd --create-home --shell /bin/false appuser

# kiro-cli, pinned. The official installer checks the archive's SHA-256 against the
# release manifest; Q_INSTALL_GLOBAL puts it in /usr/local/bin for every user.
ARG KIRO_CLI_VERSION=3.5.0
RUN curl -fsSL https://cli.kiro.dev/install -o /tmp/kiro-install.sh && \
    Q_INSTALL_GLOBAL=1 bash /tmp/kiro-install.sh --version "${KIRO_CLI_VERSION}" --force --no-modify-path && \
    rm -f /tmp/kiro-install.sh && \
    kiro-cli --version

# Every project install is constrained to the versions uv.lock pins, which the tests ran on.
COPY uv.lock scripts/uv_lock_constraints.py /tmp/lock/
RUN python /tmp/lock/uv_lock_constraints.py /tmp/lock/uv.lock > /tmp/constraints.txt && \
    rm -rf /tmp/lock/

COPY libs/common/ /tmp/src/common/
COPY smithy-generated/control-plane-python-server/ /tmp/src/control-plane-server/
COPY packages/ontology-engine/pyproject.toml /tmp/src/ontology-engine/pyproject.toml
COPY packages/ontology-engine/src/ /tmp/src/ontology-engine/src/
COPY packages/context-manager/pyproject.toml /tmp/src/context-manager/pyproject.toml
COPY packages/context-manager/src/ /tmp/src/context-manager/src/
COPY coa-ai/workflow-agents/pyproject.toml /tmp/src/workflow-agents/pyproject.toml
COPY coa-ai/workflow-agents/src/ /tmp/src/workflow-agents/src/
COPY coa-ai/gold-set-validator/pyproject.toml /tmp/src/gold-set/pyproject.toml
COPY coa-ai/gold-set-validator/src/ /tmp/src/gold-set/src/

# --no-sources: the workspace members resolve to the copies listed here, not to
# `workspace = true`. Non-editable installs, so /tmp/src is removed afterwards.
RUN pip install --no-cache-dir uv==0.13.4 && \
    uv pip install --system --python /usr/bin/python3.12 --no-cache --no-sources \
        --constraint /tmp/constraints.txt \
        /tmp/src/common/ /tmp/src/control-plane-server/ /tmp/src/ontology-engine/ \
        /tmp/src/context-manager/ /tmp/src/workflow-agents/ /tmp/src/gold-set/ && \
    rm -rf /tmp/src/ && \
    pip install --no-cache-dir -c /tmp/constraints.txt --upgrade pip "setuptools>=78.1.1" && \
    pip uninstall -y uv msgpack && \
    hash -r && ! command -v uv && ! command -v uvx

# Strip owlready2's unused Pellet JARs but keep the directory (see packages/ontology-engine/Dockerfile).
RUN PELLET_DIR="$(python -c 'import owlready2, os; print(os.path.join(os.path.dirname(owlready2.__file__), "pellet"))')" && \
    find "$PELLET_DIR" -mindepth 1 -delete && \
    python -c "import owlready2; print('owlready2', owlready2.VERSION, 'OK')"

ARG PREFER_IPV4=true
RUN if [ "$PREFER_IPV4" = "true" ]; then echo "precedence ::ffff:0:0/96 100" >> /etc/gai.conf; fi

USER appuser
ENV HOME=/home/appuser

COPY scripts/image_import_check.py /tmp/
RUN python /tmp/image_import_check.py coa_gold_set.worker coa_gold_set.harness coa_gold_set.confirm --optional llama_index

CMD ["python", "-m", "coa_gold_set.worker"]
