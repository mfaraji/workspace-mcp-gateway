.DEFAULT_GOAL := deploy

# Build, push and ask Orion over SSH to deploy. Orion only runs the images (mfaraji/infra).
.PHONY: deploy deploy-check publish status rollback
deploy deploy-check publish status rollback:
	@python3 scripts/orion_release.py $(if $(filter deploy-check,$@),check,$@)
