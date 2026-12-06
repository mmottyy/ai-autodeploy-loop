# Example production image for a small Go web app that embeds web/ (adapt it to your stack).
# The point: the production build runs the tests, so a commit with failing tests can never be deployed,
# even if something skipped the loop's own verification (for example, a forged .deploy/request).
#
# Rules this example follows (test-dockerignore.sh checks the first three):
# - .dockerignore excludes everything and lets back in only what the COPY lines need
# - every RUN uses --network=none (tests are agent-written code; they must not reach the network)
# - tests run in their own stage. If a test rewrites files in /src, the build stage never sees it
# - BuildKit skips stages the final image does not use, so the build stage copies a marker file from the test stage
# Pin the base images (tag or digest) and bump them on purpose.

# ---- sources (shared by the test and build stages) ----
FROM golang:1.24-bookworm AS src
WORKDIR /src
COPY go.mod ./
COPY *.go ./
COPY web ./web
ENV CGO_ENABLED=0

# ---- tests ----
FROM src AS test
RUN --network=none go test -trimpath ./... && touch /test-ok

# ---- build ----
FROM src AS build
# Forces the test stage to run; only the marker file is carried over
COPY --from=test /test-ok /tmp/test-ok
RUN --network=none go build -trimpath -ldflags="-s -w" -o /out/app .

# ---- runtime: no shell, no package manager, not root ----
FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /out/app /app
USER nonroot:nonroot
ENV PORT=8080
EXPOSE 8080
# The binary checks its own health, so the healthcheck works without a shell or curl
HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=3 CMD ["/app", "-healthcheck"]
ENTRYPOINT ["/app"]
