###############################################################################
# Phase 4: container image repository of the AI analyst agent Lambda.
# CD (.github/workflows/cd.yml) builds Dockerfile.agent for linux/arm64 and
# pushes `<git-sha>` + `latest` BEFORE terraform apply; the agent Lambda
# (agent.tf) pins the pushed digest (`<repo>@sha256:...`).
###############################################################################
module "agent_ecr" {
  source = "../../modules/ecr"

  name = "${var.project}-agent"
}
