.DEFAULT_GOAL := deploy

# Shared release client lives in the sibling infra checkout.
ORION_DEPLOY ?= ../infra/deployment/deploy.py
DEPLOY_APP := gateway
.PHONY: deploy deploy-check publish status rollback
deploy deploy-check publish status rollback:
	@python3 "$(ORION_DEPLOY)" $(if $(filter deploy-check,$@),check,$@) $(DEPLOY_APP)
