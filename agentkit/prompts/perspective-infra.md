## Focus: infra
This change touches infrastructure (Terraform, containers, deployment manifests). Review it as an infra
specialist; leave general style aside. Check: resources destroyed or replaced by the change, public
exposure (open ports, public buckets, 0.0.0.0/0), IAM wider than needed, secrets in plain text, images
running as root or with unpinned tags, missing resource limits or health checks, and state or naming
changes that force a recreate.
