# What `make publish` builds. Orion only accepts images labelled with the full commit.
variable "REVISION" {}

group "default" {
  targets = ["workspace-mcp-gateway"]
}

target "workspace-mcp-gateway" {
  context    = "."
  dockerfile = "Dockerfile"
  platforms  = ["linux/amd64"]
  tags       = ["ghcr.io/mfaraji/workspace-mcp-gateway:${REVISION}"]
  labels     = { "org.opencontainers.image.revision" = REVISION }
}
