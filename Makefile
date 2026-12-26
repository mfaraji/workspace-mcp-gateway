.DEFAULT_GOAL := help

# Needs a one-time `docker login ghcr.io` with a token that has write:packages.
IMAGE ?= ghcr.io/mfaraji/workspace-mcp-gateway
# Not `latest` or a release tag.
TAG ?= deploy-$(shell git describe --always --dirty)
PLATFORM ?= linux/amd64

.PHONY: help build deploy

help:
	@echo "make build   build the image and push it to ghcr.io"
	@echo "make deploy  build (further deploy steps go here)"

build:
	docker buildx build --platform $(PLATFORM) \
		--label org.opencontainers.image.source=https://github.com/mfaraji/workspace-mcp-gateway \
		-t $(IMAGE):$(TAG) --push .

deploy: build
