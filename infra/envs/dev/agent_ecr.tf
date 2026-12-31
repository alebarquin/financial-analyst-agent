###############################################################################
# Phase 4: container image repository of the AI analyst agent Lambda.
# CD (.github/workflows/cd.yml) builds Dockerfile.agent for linux/arm64 and
# pushes `<git-sha>` + `latest`; the agent Lambda (next PR) pins the digest.
###############################################################################
module "agent_ecr" {
  source = "../../modules/ecr"

  name = "${var.project}-agent"
}
