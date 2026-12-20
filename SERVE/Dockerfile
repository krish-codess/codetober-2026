# tensock and loadgen as static musl binaries on an empty base image: no shell, no package manager.
# The container health check is `tensock healthcheck`, which speaks HTTP itself.
FROM rust:1.99-alpine AS build
RUN apk add --no-cache musl-dev
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
# Build dependencies once, in their own layer, so source edits do not recompile them.
RUN mkdir -p src/bin/loadgen && echo 'fn main() {}' > src/main.rs && echo 'fn main() {}' > src/bin/loadgen/main.rs \
    && touch src/lib.rs && cargo build --release --locked && rm -rf src
COPY src src
COPY migrations migrations
RUN touch src/main.rs src/lib.rs src/bin/loadgen/main.rs && cargo build --release --locked

# For one-shot jobs that chain commands (compose `migrate`); the proxy image below has no shell.
FROM alpine:3.22 AS tools
COPY --from=build /src/target/release/tensock /src/target/release/loadgen /usr/local/bin/
USER 65534:65534

FROM scratch
COPY --from=build /src/target/release/tensock /src/target/release/loadgen /usr/local/bin/
USER 65534:65534
EXPOSE 6432 9930
HEALTHCHECK --interval=5s --timeout=3s --retries=6 CMD ["tensock", "healthcheck", "127.0.0.1:9930"]
ENTRYPOINT ["tensock"]
CMD ["serve"]
