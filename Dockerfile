# syntax=docker/dockerfile:1
FROM alpine:3.24 AS python-builder

WORKDIR /tmp

RUN apk add --no-cache \
        ca-certificates \
        wget \
        gcc \
        g++ \
        make \
        musl-dev \
        linux-headers \
        openssl-dev \
        zlib-dev \
        bzip2-dev \
        readline-dev \
        sqlite-dev \
        libffi-dev \
        xz-dev \
        ncurses-dev \
        tk-dev \
        util-linux-dev

ARG PYTHON_VERSION=3.14.9
RUN wget https://www.python.org/ftp/python/${PYTHON_VERSION}/Python-${PYTHON_VERSION}.tar.xz && \
    tar -xf Python-${PYTHON_VERSION}.tar.xz

WORKDIR /tmp/Python-${PYTHON_VERSION}

# musl can change `errno` while a thread waits to resume, and only debug builds of Python restore it. Without this edit,
# healthy connections fail with `BlockingIOError`. https://github.com/python/cpython/issues/161769
RUN sed -i '/^_PyThreadState_Attach(/,/^}/s/^#if defined(Py_DEBUG)$/#if 1/' Python/pystate.c && \
    test "$(grep -c '^#if 1$' Python/pystate.c)" -eq 2

# PGO (--enable-optimizations) disabled: hangs on Alpine/musl in test_datetime
# Still optimized with: -O2, LTO, stripped binaries
# `--disable-gil`: `--workers` are threads, so the GIL caps them. Measured 2.85x at 8 workers;
# with the GIL on, adding workers only makes runs slower.
RUN CFLAGS="-O2 -fno-omit-frame-pointer" \
    CXXFLAGS="-O2 -fno-omit-frame-pointer" \
    LDFLAGS="-Wl,--strip-all" \
    ./configure \
        --prefix=/opt/python \
        --enable-shared \
        --with-lto \
        --disable-gil \
        --disable-test-modules \
        --with-system-ffi \
        --with-ensurepip=install

RUN make -j$(nproc) && make install

RUN find /opt/python -depth \
    \( \
        \( -type d -a \( -name test -o -name tests -o -name idle_test \) \) \
        -o \( -type f -a \( -name '*.pyc' -o -name '*.pyo' -o -name 'libpython*.a' \) \) \
    \) -exec rm -rf '{}' + && \
    rm -rf /opt/python/lib/python3.14/test \
           /opt/python/lib/python3.14/tkinter \
           /opt/python/lib/python3.14/turtledemo \
           /opt/python/lib/python3.14/idlelib

FROM alpine:3.24 AS app-builder

WORKDIR /app

COPY --from=python-builder /opt/python /opt/python

ENV PATH="/opt/python/bin:$PATH"
ENV LD_LIBRARY_PATH="/opt/python/lib"

RUN apk add --no-cache \
        gcc \
        g++ \
        musl-dev \
        libffi-dev \
        openssl-dev \
        cargo \
        rust

RUN python3.14t -m venv /opt/venv

COPY pyproject.toml README.md ./

RUN mkdir -p src/schemathesis && \
    touch src/schemathesis/__init__.py

RUN /opt/venv/bin/pip install --no-cache-dir --upgrade pip && \
    /opt/venv/bin/pip install --no-cache-dir ".[allure,soap]"

COPY src ./src

RUN /opt/venv/bin/pip install --no-cache-dir --no-deps --force-reinstall ./

RUN /opt/venv/bin/pip install --no-cache-dir --upgrade pip && \
    /opt/venv/bin/pip install --no-cache-dir tracecov==0.28.0

RUN find /opt/venv -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete && \
    find /opt/venv -type d -name __pycache__ -delete

FROM alpine:3.24 AS runtime

LABEL Name=Schemathesis

WORKDIR /app

COPY --from=python-builder /opt/python /opt/python

COPY --from=app-builder /opt/venv /opt/venv

RUN apk add --no-cache ca-certificates libgcc libstdc++ sqlite-libs

RUN addgroup --gid 1000 -S schemathesis && \
    adduser --uid 1000 -D -S schemathesis -G schemathesis -s /sbin/nologin


RUN printf 'import os\nif os.environ.get("SCHEMATHESIS_COVERAGE", "true").lower() != "false":\n    import tracecov\n    tracecov.schemathesis.install()\n' > /app/hooks.py && \
    chown -R 1000:1000 /app

USER schemathesis

ENV PATH="/opt/venv/bin:/opt/python/bin:$PATH"
ENV LD_LIBRARY_PATH="/opt/python/lib"
ENV VIRTUAL_ENV=/opt/venv

ENV PYTHON_GIL=0
ENV SCHEMATHESIS_COVERAGE=true
ENV SCHEMATHESIS_DOCKER_IMAGE=3.14t-alpine
ENV SCHEMATHESIS_HOOKS=/app/hooks.py

ENTRYPOINT ["schemathesis"]
