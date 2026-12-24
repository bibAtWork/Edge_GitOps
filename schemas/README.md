# Kubernetes JSON schemas

What kubeconform validates the overlays against in CI, so that no run depends on a
download. Fetched from [kubernetes-json-schema](https://github.com/yannh/kubernetes-json-schema)
and [CRDs-catalog](https://github.com/datreeio/CRDs-catalog), with descriptions removed.
Argo schemas are not here: CI generates them from the pinned Argo Workflows release.

Do not edit by hand.

```bash
python -m scripts.ci.kube_schemas sync            # a new resource type fails CI: add its schema
python -m scripts.ci.kube_schemas sync --refresh  # an upgrade added fields: fetch all again
```

Types listed in `unpublished.txt` have no published schema and are not validated.
