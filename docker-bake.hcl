# What `make publish` builds. Orion only accepts images labelled with the full commit.
# scripts/orion_release.py sets the variables.
variable "REVISION" {}

# True when the commit is the tip of main.
variable "LATEST" {
  default = false
}

group "default" {
  targets = ["workspace-mcp-gateway"]
}

target "workspace-mcp-gateway" {
  context    = "."
  dockerfile = "Dockerfile"
  platforms  = ["linux/amd64"]
  tags = concat(
    ["ghcr.io/mfaraji/workspace-mcp-gateway:${REVISION}"],
    LATEST ? ["ghcr.io/mfaraji/workspace-mcp-gateway:latest"] : [],
  )
  labels = { "org.opencontainers.image.revision" = REVISION }
}
