# Kubernetes JSON schemas

What kubeconform validates the overlays against in CI, so that no run depends on a
download. Descriptions are removed. Built-in types are those of the Kubernetes minor in
`versions.env` ([kubernetes-json-schema](https://github.com/yannh/kubernetes-json-schema));
custom types are built from the CRDs the repository applies, the CRDs the pinned charts
ship, and Cilium's sources at the chart's tag. Only types none of those carry come from
the unpinned [CRDs-catalog](https://github.com/datreeio/CRDs-catalog).
Argo schemas are not here: CI generates them from the pinned Argo Workflows release.

Do not edit by hand. `schema-refresh.yml` rebuilds them when a push to `ops/talos_linux`
can have moved a pinned version, and opens a pull request if anything differs.

```bash
python -m scripts.ci.kube_schemas sync            # a new resource type fails CI: add its schema
python -m scripts.ci.kube_schemas sync --refresh  # what the workflow runs; needs helm
```

Types listed in `unpublished.txt` have no published schema and are not validated.
