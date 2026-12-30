# State bucket is created by infra/bootstrap. No profile here on purpose:
# credentials come from AWS_PROFILE=dev locally and from OIDC in CI.
# S3 native locking (use_lockfile) replaces the old DynamoDB lock table.
#
# Partial backend configuration: the bucket name contains the AWS account id, so
# it is NOT committed. Locally it comes from the git-ignored backend.hcl (copy
# backend.hcl.example):
#   AWS_PROFILE=dev terraform init -backend-config=backend.hcl
# CI passes -backend-config="bucket=..." built from the AWS_ACCOUNT_ID secret.
terraform {
  backend "s3" {
    # bucket: from backend.hcl (financial-analyst-agent-tfstate-<account-id>)
    key          = "envs/dev/terraform.tfstate"
    region       = "us-east-1"
    encrypt      = true
    use_lockfile = true
  }
}
