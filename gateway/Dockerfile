# Gateway: Go Flight SQL server with embedded DuckDB (duckdb-go needs cgo and glibc).
FROM golang:1.27.4-trixie AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY *.go ./
RUN go vet -tags duckdb_arrow ./... \
 && go test -tags duckdb_arrow ./... \
 && CGO_ENABLED=1 go build -tags duckdb_arrow -trimpath -ldflags='-s -w' -o /out/gateway . \
 && /out/gateway install-extensions

FROM debian:trixie-20261123-slim
RUN useradd --create-home --uid 10001 gateway
COPY --from=build /out/gateway /usr/local/bin/gateway
COPY --from=build --chown=gateway /root/.duckdb /home/gateway/.duckdb
USER gateway
EXPOSE 31337 9090
ENTRYPOINT ["gateway"]
