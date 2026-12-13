# Self-hosted GitHub Actions runner for private repositories, run on Railway.
# Railway containers cannot start Docker, so job `services:` containers are not
# available; PostgreSQL 17 is installed here and started by the job instead.
FROM myoung34/github-runner:ubuntu-noble
# The weekly podman prune on the Fedora docker runners skips images with this label (run-docker.sh).
LABEL io.bookchaowalit.ci-runner="keep"

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg lsb-release \
 && install -d /usr/share/postgresql-common/pgdg \
 && curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc \
      -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
 && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt $(lsb_release -cs)-pgdg main" \
      > /etc/apt/sources.list.d/pgdg.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends postgresql-17 \
 && rm -rf /var/lib/apt/lists/*

# Disposable test database: local connections only, trust auth, no secrets.
RUN sed -i "s/^#\?listen_addresses.*/listen_addresses = '127.0.0.1'/" /etc/postgresql/17/main/postgresql.conf \
 && printf 'local all all trust\nhost all all 127.0.0.1/32 trust\nhost all all ::1/128 trust\n' \
      > /etc/postgresql/17/main/pg_hba.conf

# Chromium's system libraries and fonts for the design floor check (platform-ci-workflows
# design-floor.yml with install-browser-deps: false; G3), baked in so no job installs them with
# apt: Playwright's own list for this OS, pinned to the checker's Playwright
# (platform-ops-cli architecture/design-floor/package-lock.json). npm is only needed for this step.
# The browser itself is not baked in: the job downloads the build its Playwright expects.
ARG PLAYWRIGHT_VERSION=1.61.0
RUN apt-get update \
 && apt-get install -y --no-install-recommends npm \
 && cd /tmp && npx -y "playwright@${PLAYWRIGHT_VERSION}" install-deps chromium \
 && apt-get purge -y npm && apt-get autoremove -y --purge \
 && rm -rf /var/lib/apt/lists/* /root/.npm /tmp/*

# Pango for apps that render PDFs with WeasyPrint (meeting-minutes imports it as it renders). Named
# here because Playwright's dependency list does not promise libpangoft2: the Fedora image had it and
# the VM 210 image did not, so the same job passed on local-* and failed on local2-* (2026-12-13).
RUN apt-get update \
 && apt-get install -y --no-install-recommends libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 \
 && rm -rf /var/lib/apt/lists/*

COPY start-postgres.sh /usr/local/bin/start-postgres
RUN chmod +x /usr/local/bin/start-postgres

# Runner slots for multi-runner.sh, hard-linked here at build time: one set of inodes in this layer,
# so the runners share page cache. Linking at runtime instead copies every file up into the
# container layer (overlayfs) and costs ~1 GB of billed memory for four runners.
# Forty-eight slots since 2026-12-07 (thirty-two from 2026-11-03 were all used); idle slots cost
# no memory.
ARG RUNNER_SLOTS=48
RUN mkdir -p /opt/runners && for i in $(seq 1 "$RUNNER_SLOTS"); do cp -al /actions-runner /opt/runners/slot$i; done
COPY multi-runner.sh /usr/local/bin/multi-runner
COPY entrypoint.sh /usr/local/bin/railway-entrypoint
COPY job-cleanup.sh /usr/local/bin/job-cleanup.sh
RUN chmod +x /usr/local/bin/multi-runner /usr/local/bin/railway-entrypoint /usr/local/bin/job-cleanup.sh
ENTRYPOINT ["/usr/local/bin/railway-entrypoint"]
CMD ["./bin/Runner.Listener", "run", "--startuptype", "service"]
