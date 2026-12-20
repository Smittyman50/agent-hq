# An agent's workbench: a persistent Python environment, files and a shell, exposed as an
# MCP server on :8770. One container per agent that needs one (workbench-1, workbench-2…).
# Python, Go and Rust are installed; Node is there to check and run JavaScript, and a
# headless Chromium (chromium-headless) to load pages: browser tests, screenshots, exports.
#
# Everything the agent makes lives in /work (a volume): its files, its virtual environment
# (/work/.venv, so installed packages persist), its saved scripts (/work/scripts) and the
# Go and Rust caches (/work/.cache). Agent HQ runs it as an unprivileged user, with a
# read-only root filesystem, CPU and memory limits, and no network except the default
# egress rules (PyPI, crates.io and the Go module proxy) through the egress proxy.
FROM python:3.13-slim

# nodejs: to check and run the JavaScript of the web apps agents build (node --check).
# PDF and graphics runtime: the system libraries that pip packages such as CairoSVG,
# WeasyPrint, pycairo and xhtml2pdf load at import (Cairo, Pango, GDK-Pixbuf), fonts for
# them to render with, and command-line tools (rsvg-convert for SVG to PDF/PNG, the
# poppler utilities to inspect, split and rasterise PDFs). The Python packages themselves
# are installed by the agent with pip_install, into /work/.venv.
# Everyday tools agents reach for: zip and unzip to package files, file to identify them,
# ps and pkill (procps) to find and stop the servers they start.
# Tk for tkinter, and a virtual display (xvfb-run) to open and test desktop windows in, with
# xdotool to press keys there (launch_check.py does, to see whether a program reacts).
# Wine (amd64 only) starts Windows programs for the launch check (launch_check.py), about
# 650 MB. Without it, programs for Windows are sent marked as not checked there.
# build-essential also gives Rust its linker (cc) and Go its C compiler for cgo. MinGW
# (amd64 only, about 570 MB with Rust's Windows target) links Rust programs for Windows.
# pkg-config and the ALSA and udev headers are what Rust's sound and gamepad crates build
# against on Linux, and the X11 and EGL libraries what its window crates (winit and those on
# top of it) load when they start.
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential git curl jq ca-certificates nodejs \
      libcairo2 libpango-1.0-0 libpangocairo-1.0-0 libpangoft2-1.0-0 libgdk-pixbuf-2.0-0 \
      shared-mime-info fontconfig fonts-dejavu-core fonts-liberation \
      librsvg2-bin poppler-utils chromium-headless-shell \
      zip unzip file procps libtk8.6 xvfb xauth xdotool \
      pkg-config libasound2-dev libudev-dev \
      libxcursor1 libxrandr2 libxinerama1 libxkbcommon-x11-0 libegl1 \
 && if [ "$(dpkg --print-architecture)" = amd64 ]; then \
      apt-get install -y --no-install-recommends wine wine64 gcc-mingw-w64-x86-64-win32; fi \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir "fastmcp>=4.2" "pyte>=0.8.2" \
 && pip download --no-cache-dir -d /opt/workbench/wheels pytest \
 && useradd --create-home --uid 1000 agent \
 && mkdir -p /work && chown agent:agent /work

# Go, from go.dev, checked against its published SHA-256. To update, bump GO_VERSION
# (or pass --build-arg GO_VERSION=1.x.y when building the images).
ARG GO_VERSION=1.26.7
RUN arch="$(dpkg --print-architecture)" \
 && case "$arch" in amd64|arm64) ;; *) echo "no Go download for $arch" >&2; exit 1 ;; esac \
 && tarball="go${GO_VERSION}.linux-${arch}.tar.gz" \
 && curl -fsSLo "/tmp/$tarball" "https://dl.google.com/go/$tarball" \
 && echo "$(curl -fsSL "https://dl.google.com/go/$tarball.sha256")  /tmp/$tarball" | sha256sum -c - \
 && tar -C /usr/local -xzf "/tmp/$tarball" \
 && rm "/tmp/$tarball" \
 && /usr/local/go/bin/go version

# Rust: the stable toolchain through rustup (minimal profile, plus rustfmt and clippy).
# The toolchain stays in the image (/usr/local/rustup, /usr/local/cargo/bin), read-only at
# run time; downloaded crates and build caches go under /work (workbench_mcp.py sets
# CARGO_HOME, GOPATH, GOMODCACHE and GOCACHE there). On amd64 it can also build for Windows
# (--target x86_64-pc-windows-gnu), which the launch check does.
ENV RUSTUP_HOME=/usr/local/rustup
RUN curl -fsSL https://sh.rustup.rs -o /tmp/rustup-init.sh \
 && CARGO_HOME=/usr/local/cargo sh /tmp/rustup-init.sh -y --no-modify-path --profile minimal \
      --default-toolchain stable --component rustfmt,clippy \
 && if [ "$(dpkg --print-architecture)" = amd64 ]; then \
      CARGO_HOME=/usr/local/cargo /usr/local/cargo/bin/rustup target add x86_64-pc-windows-gnu; fi \
 && rm /tmp/rustup-init.sh \
 && chmod -R a+rX /usr/local/rustup /usr/local/cargo \
 && /usr/local/cargo/bin/rustc --version && /usr/local/cargo/bin/cargo --version

COPY workbench_mcp.py launch_check.py terminal.py /opt/workbench/
COPY --chmod=755 chromium-headless /usr/local/bin/chromium-headless
USER agent
WORKDIR /work
# GOTOOLCHAIN=local: never download another Go toolchain because a go.mod asks for one.
# GOFLAGS=-modcacherw: a module cache that can be cleaned up without chmod.
# CARGO_BUILD_JOBS=2: as many compile jobs as the container has CPUs.
ENV WORKBENCH_DIR=/work PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PATH=/usr/local/cargo/bin:/usr/local/go/bin:$PATH \
    GOTOOLCHAIN=local GOFLAGS=-modcacherw CARGO_BUILD_JOBS=2 CARGO_TERM_COLOR=never \
    CHROME_PATH=/usr/local/bin/chromium-headless PUPPETEER_EXECUTABLE_PATH=/usr/local/bin/chromium-headless \
    ARCHIFY_CHROME=/usr/local/bin/chromium-headless ARCHIFY_CHROME_NO_SANDBOX=1
EXPOSE 8770
CMD ["python", "/opt/workbench/workbench_mcp.py"]
