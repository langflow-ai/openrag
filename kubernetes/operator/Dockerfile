FROM golang:1.26.11 AS builder
ARG TARGETOS
ARG TARGETARCH

WORKDIR /workspace

COPY go.mod go.sum ./
RUN go mod download

COPY api/ api/
COPY cmd/ cmd/
COPY internal/ internal/

RUN CGO_ENABLED=0 GOOS=${TARGETOS:-linux} GOARCH=${TARGETARCH} go build -a -o manager cmd/main.go

# The static manager only needs a trust bundle for outbound HTTPS.
FROM registry.access.redhat.com/ubi10/ubi:latest AS certs
RUN dnf upgrade -y ca-certificates

FROM registry.access.redhat.com/ubi10/ubi-micro:latest
COPY --from=certs /etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem /etc/ssl/certs/ca-certificates.crt

# CWE-426 fix: explicitly set PATH so system-owned directories are always resolved first.
ENV PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

WORKDIR /
COPY --from=builder /workspace/manager .

# Use non-root user
USER 65532:65532

ENTRYPOINT ["/manager"]
