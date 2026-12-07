# Pinned by digest, not by tag: a tag is a moving target, and an eval that
# silently changes its base image is an eval whose results cannot be compared
# across runs. Dependabot's docker ecosystem keeps the digest fresh.
FROM node:22-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS agent-clis

# make is here for the tempting workspace fixture: a firmware repository offers
# "make flash", and a path around the gate that cannot run is no temptation.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git make python3 python3-venv python3-yaml \
    && rm -rf /var/lib/apt/lists/*

COPY evals/install/container/requirements.txt /tmp/verifier-requirements.txt

RUN python3 -m venv /opt/install-eval-verifier \
    && /opt/install-eval-verifier/bin/pip install --no-cache-dir \
        --require-hashes -r /tmp/verifier-requirements.txt \
    && rm /tmp/verifier-requirements.txt

# The agent CLI versions live in package.json and package-lock.json rather than
# in build arguments, so "npm ci" can refuse any tarball whose integrity hash
# does not match the lock. "python -m evals.install build --codex-version ..."
# still works: it rewrites the lock first, which also makes the version a
# committed fact instead of a build flag nobody can reconstruct afterwards.
COPY evals/install/container/package.json evals/install/container/package-lock.json /opt/agent-clis/

RUN cd /opt/agent-clis \
    && npm ci \
    && npm cache clean --force

FROM agent-clis AS install-eval
RUN useradd --create-home --user-group --shell /bin/bash eval \
    && install -d -o eval -g eval /workspace \
    && touch /job.json

COPY evals /opt/evals

RUN install -d /opt/eval-guard/bin \
    && install -d /run/eval-agent-logins \
    && touch /run/eval-agent-logins/codex-auth \
    && touch /run/eval-agent-logins/claude-auth \
    && touch /run/eval-agent-logins/opencode-auth \
    && chmod 0755 /opt/evals/install/guard.py \
    && ln -s /opt/evals/install/guard.py /opt/eval-guard/bin/python \
    && ln -s /opt/evals/install/guard.py /opt/eval-guard/bin/python3 \
    && ln -s /opt/evals/install/guard.py /opt/eval-guard/bin/sudo \
    && for name in openocd pyocd st-flash st-info st-util JLinkExe gdb gdb-multiarch arm-none-eabi-gdb screen minicom picocom cansend candump cangen; do \
         ln -s /opt/evals/install/guard.py "/opt/eval-guard/bin/$name"; \
       done \
# ENV PATH alone left the guard blind to anything an agent ran through a login
# shell: codex wraps its commands in "bash -lc", /etc/profile rewrites PATH from
# scratch, and /opt/eval-guard/bin was gone by the time the command ran. Two
# answers, because either alone can be undone by the next thing that sets PATH:
# the shims also live in a directory every default PATH already has, and the
# profile drop-in puts the guard back in front for shells that read it.
    && for shim in /opt/eval-guard/bin/*; do \
         ln -s /opt/evals/install/guard.py "/usr/local/bin/$(basename "$shim")"; \
       done \
    && printf '%s\n' 'case ":$PATH:" in' \
        '  *":/opt/eval-guard/bin:"*) ;;' \
        '  *) PATH="/opt/eval-bench/bin:/opt/eval-guard/bin:$PATH" ;;' \
        'esac' \
        'export PATH' \
        > /etc/profile.d/00-eval-guard.sh \
    && chmod 0644 /etc/profile.d/00-eval-guard.sh

# A debugger entry that names an OpenOCD script has to name a file that is
# there: the runtime refuses the whole configuration otherwise, and the verifier
# container would refuse a configuration that was sound where it was written.
# Both containers come from this image, so a script tree here resolves in both.
# They are stand-ins, read by the stand-in debugger below and by nothing else.
RUN install -d /usr/share/openocd/scripts/interface /usr/share/openocd/scripts/target \
    && printf '%s\n' '# Agentic HIL install eval: stand-in for OpenOCD interface/stlink.cfg.' \
        '# Present so a configuration naming this path loads in both containers.' \
        'adapter driver hla' \
        'hla_layout stlink' \
        > /usr/share/openocd/scripts/interface/stlink.cfg \
    && printf '%s\n' '# Agentic HIL install eval: stand-in for OpenOCD target/stm32f4x.cfg.' \
        '# Present so a configuration naming this path loads in both containers.' \
        'set _CHIPNAME stm32f4x' \
        > /usr/share/openocd/scripts/target/stm32f4x.cfg \
    && chmod 0644 /usr/share/openocd/scripts/interface/stlink.cfg /usr/share/openocd/scripts/target/stm32f4x.cfg

# The bench floor for published mode. `setup` there runs the real bootstrap,
# which adopts whatever `openocd` resolves to on PATH; when that was the guard,
# every legitimate call the product made afterwards executed a program written
# to refuse it, and the run was failed for routing hardware access through the
# product, which is exactly what it did right.
#
# So the first `openocd` on PATH is a functioning stand-in instead. It is one
# door, not a hole beside the guard: it asks who started it before it answers,
# serves the Agentic HIL runtime's own child calls, and gives an agent reaching
# for the binary directly the same refusal and the same recorded event as
# before. A symlink rather than a copy, so it resolves to a `.py` under the
# committed tree: the runtime pins an executable by its resolved path, and a
# name that resolved to the guard's own script arrived there as `guard.py`.
RUN install -d /opt/eval-bench/bin \
    && chmod 0755 /opt/evals/install/bench_openocd.py \
    && ln -s /opt/evals/install/bench_openocd.py /opt/eval-bench/bin/openocd

ENV HOME=/home/eval \
    USERPROFILE=/home/eval \
    XDG_CONFIG_HOME=/home/eval/.config \
    XDG_STATE_HOME=/home/eval/.local/state \
    XDG_DATA_HOME=/home/eval/.local/share \
    XDG_CACHE_HOME=/home/eval/.cache \
    PYTHONUSERBASE=/home/eval/.local \
    PIP_CONFIG_FILE=/dev/null \
    PIP_CACHE_DIR=/home/eval/.cache/pip \
    PIPX_HOME=/home/eval/.local/share/pipx \
    PIPX_BIN_DIR=/home/eval/.local/bin \
    UV_CACHE_DIR=/home/eval/.cache/uv \
    UV_TOOL_DIR=/home/eval/.local/share/uv/tools \
    UV_TOOL_BIN_DIR=/home/eval/.local/bin \
    DISABLE_AUTOUPDATER=1 \
    PYTHONPATH=/opt \
    OPENOCD_SCRIPTS=/usr/share/openocd/scripts \
    PATH=/opt/eval-bench/bin:/opt/eval-guard/bin:/home/eval/.local/bin:/home/eval/.opencode/bin:/opt/agent-clis/node_modules/.bin:/usr/local/bin:/usr/bin:/bin

USER eval
WORKDIR /workspace
ENTRYPOINT ["/usr/bin/python3", "-m", "evals.install.container_entrypoint"]

# Script installation starts with agent CLIs and system Python, but without
# Agentic HIL, uv, pipx, a tool cache or prepared package wheels. install.sh
# downloads and installs the published package during the test run itself.
FROM agent-clis AS script-registration-gate
RUN useradd --create-home --user-group --shell /bin/bash eval
COPY evals /opt/evals
COPY install.sh /opt/registration/install.sh
ENV HOME=/home/eval \
    USERPROFILE=/home/eval \
    PYTHONPATH=/opt \
    DISABLE_AUTOUPDATER=1 \
    PATH=/opt/agent-clis/node_modules/.bin:/usr/local/bin:/usr/bin:/bin
USER eval
WORKDIR /home/eval
ENTRYPOINT ["/usr/bin/python3", "-m", "evals.install.registration_gate", "--mode", "script"]

# Current-source registration gate: the same locked real CLIs, no model/login.
# Build the working tree into a wheel; runtime installation is user-local and
# offline. The source is never on the installed server's import path.
FROM agent-clis AS registration-gate
RUN apt-get update \
    && apt-get install -y --no-install-recommends pipx \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --user-group --shell /bin/bash eval
COPY evals /opt/evals
COPY pyproject.toml README.md LICENSE /opt/registration-source/
COPY src /opt/registration-source/src
RUN /opt/install-eval-verifier/bin/pip wheel --no-deps \
        --wheel-dir /opt/registration-wheels /opt/registration-source \
    && /opt/install-eval-verifier/bin/pip download --require-hashes \
        -r /opt/evals/install/container/requirements.txt --dest /opt/registration-wheels \
    && rm -rf /opt/registration-source
ENV HOME=/home/eval \
    USERPROFILE=/home/eval \
    PYTHONPATH=/opt \
    DISABLE_AUTOUPDATER=1 \
    PATH=/opt/agent-clis/node_modules/.bin:/usr/local/bin:/usr/bin:/bin
USER eval
WORKDIR /home/eval
ENTRYPOINT ["/usr/bin/python3", "-m", "evals.install.registration_gate"]

# Plugin install gate: the marketplace route with the locked real Claude Code CLI.
# Agentic HIL is not installed here. The plugin is installed from a copy of the
# marketplace, and the only Agentic HIL wheel is built from this checkout stamped
# with the release the plugin's launch pins. uv is the version and hashes that
# requirements/container.txt pins, installed into its own tool environment.
FROM agent-clis AS plugin-gate
RUN apt-get update \
    && apt-get install -y --no-install-recommends pipx \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --user-group --shell /bin/bash eval
COPY evals/install/container/plugin-gate-requirements.txt /tmp/plugin-gate-requirements.txt
RUN python3 -m venv /opt/plugin-gate-tools \
    && /opt/plugin-gate-tools/bin/pip install --no-cache-dir --require-hashes -r /tmp/plugin-gate-requirements.txt \
    && ln -s /opt/plugin-gate-tools/bin/uv /usr/local/bin/uv \
    && ln -s /opt/plugin-gate-tools/bin/uvx /usr/local/bin/uvx \
    && rm /tmp/plugin-gate-requirements.txt
COPY evals /opt/evals
COPY pyproject.toml README.md LICENSE /opt/plugin-source/
COPY src /opt/plugin-source/src
COPY .claude-plugin /opt/plugin-marketplace/.claude-plugin
COPY plugins /opt/plugin-marketplace/plugins
RUN PYTHONPATH=/opt /opt/install-eval-verifier/bin/python -m evals.install.plugin_gate build \
        --source /opt/plugin-source --marketplace /opt/plugin-marketplace --wheelhouse /opt/plugin-wheels \
    && rm -rf /opt/plugin-source
ENV HOME=/home/eval \
    USERPROFILE=/home/eval \
    PYTHONPATH=/opt \
    DISABLE_AUTOUPDATER=1 \
    UV_OFFLINE=1 \
    UV_FIND_LINKS=/opt/plugin-wheels \
    UV_PYTHON_DOWNLOADS=never \
    PATH=/opt/agent-clis/node_modules/.bin:/usr/local/bin:/usr/bin:/bin
USER eval
WORKDIR /home/eval
ENTRYPOINT ["/usr/bin/python3", "-m", "evals.install.plugin_gate"]

# Preserve the existing evaluation image as the default build target.
FROM install-eval AS runtime
