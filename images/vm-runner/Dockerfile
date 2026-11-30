# Launcher image for Actions Runner Controller pods that run each job in a
# throwaway copy of the Windows guest (docs/github-runner.md). The pod mounts
# a published base (local-vm.py publish-base) read-only at /base and gets
# /dev/kvm from a device plugin; ARC sets ACTIONS_RUNNER_INPUT_JITCONFIG.
FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      qemu-system-x86 qemu-utils openssh-client python3 curl libarchive-tools ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY scripts /opt/fswth/scripts
# Run state (the overlay disk) lives under $HOME: the pod's work volume.
ENV HOME=/work
# Progress reaches the pod log as it happens, not when the launcher exits.
ENV PYTHONUNBUFFERED=1
WORKDIR /work
ENTRYPOINT ["python3", "/opt/fswth/scripts/github-runner-once.py", "--state", "/base", \
            "--results", "/work/results", "--print-console"]
