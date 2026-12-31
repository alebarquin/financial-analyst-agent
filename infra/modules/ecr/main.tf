###############################################################################
# Private ECR repository for a container-image Lambda.
#
# Tags are MUTABLE so CD can push both `<git-sha>` and `latest`, but nothing
# ever deploys a tag: Lambda is always pinned to the immutable image digest
# (`<repo>@sha256:...`), so moving `latest` never changes what runs.
#
# Cost: storage is $0.10/GB-month; the lifecycle policy keeps a handful of
# images (~150-250 MB each, compressed), i.e. a few cents per month. Basic scan
# on push is free. AES256 (SSE with an AWS owned key) is free; no KMS CMK.
###############################################################################
resource "aws_ecr_repository" "this" {
  name                 = var.name
  image_tag_mutability = "MUTABLE"
  force_delete         = false

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "AES256"
  }
}

resource "aws_ecr_lifecycle_policy" "this" {
  repository = aws_ecr_repository.this.name

  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Expire untagged images after ${var.untagged_expiry_days} day(s)"
        selection = {
          tagStatus   = "untagged"
          countType   = "sinceImagePushed"
          countUnit   = "days"
          countNumber = var.untagged_expiry_days
        }
        action = { type = "expire" }
      },
      {
        rulePriority = 2
        description  = "Keep only the ${var.keep_tagged_images} most recent tagged images"
        selection = {
          tagStatus      = "tagged"
          tagPatternList = ["*"]
          countType      = "imageCountMoreThan"
          countNumber    = var.keep_tagged_images
        }
        action = { type = "expire" }
      },
    ]
  })
}
