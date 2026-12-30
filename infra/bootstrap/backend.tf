# This stack creates its own state bucket. The bucket already exists, so the
# stack's state lives in it, under a key outside the "envs/" prefix that the CI
# roles can access.
#
# Partial backend configuration: the bucket name contains the AWS account id, so
# it is NOT committed. It comes from the git-ignored backend.hcl (copy
# backend.hcl.example and fill it in):
#   AWS_PROFILE=dev terraform init -backend-config=backend.hcl
#
# Bootstrapping from scratch (the bucket does not exist yet):
#   1. Comment out the terraform block below so the first apply uses local state.
#   2. AWS_PROFILE=dev terraform init && AWS_PROFILE=dev terraform apply
#   3. Uncomment the block, then run
#      `AWS_PROFILE=dev terraform init -migrate-state -backend-config=backend.hcl`
#      and answer "yes" to copy the local state into S3.
#   4. Run `AWS_PROFILE=dev terraform plan` (expect "No changes"), then delete the local
#      terraform.tfstate* files. They are git-ignored; never commit them.
#
# No profile in this block on purpose (CI uses OIDC); always run with AWS_PROFILE=dev.

terraform {
  backend "s3" {
    # bucket: from backend.hcl (financial-analyst-agent-tfstate-<account-id>)
    key          = "bootstrap/terraform.tfstate"
    region       = "us-east-1"
    encrypt      = true
    use_lockfile = true
  }
}
