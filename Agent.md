# Operating notes

Facts that are true today, not obvious from the manifests, and expensive to
rediscover. Decisions live in [docs/adr/](docs/adr/), procedures in
[docs/runbooks/](docs/runbooks/), open work in [docs/backlog.md](docs/backlog.md).
Keep this file to about one page: record the rule, and leave the story of how it
was found to the commit history.

## Testing reachability

Test the Gateway from **outside the cluster**, from a LAN host and from a
Tailscale client. A test pod is subject to its own egress policy towards the
backend it reaches through the Gateway, so it gets refusals that no real client
sees.

## Gateway network policy uses container ports

Envoy Gateway serves listeners 80 and 443 on **10080 and 10443** inside the pod,
so the proxy needs no `CAP_NET_BIND_SERVICE`. External traffic arrives on those
ports. A policy that names 80 and 443 looks right and drops every connection.

Do not move to the low ports: Talos confines pods with SELinux, and binding them
directly needs `privileged: true`.

## Gateway VIP: the shared label and policy-first ordering

- The LoadBalancer pool and the L2 announcement policy both select
  `io.cilium.gateway/owning-gateway: homelab-gateway`. The `EnvoyProxy` resource
  puts that label on the generated Service. Renaming or dropping it loses the VIP
  without an error.
- Cilium evaluates L2 announcement **when a Service is created or updated**. The
  pool and policy must exist before the Service. Otherwise the Service shows an
  address that nothing answers for: connections time out with no Hubble drop.
  Check for the lease (`kubectl get lease -n kube-system | grep l2announce`).

## Tailscale subnet router

It must run in kernel mode (`TS_USERSPACE=false`), and Cilium's `devices` must
include `tailscale0`. In userspace mode, or without the device, Cilium cannot
tell where the traffic comes from.

## Telegram chat ids

Write `chatid` as a single-quoted string with no embedded double quotes. Embedded
quotes are sent to Telegram, which answers 400.

## Non-root pods and new Longhorn volumes

A fresh volume is mounted owned by root. A non-root pod that writes to it needs
`fsGroup`, with `fsGroupChangePolicy: OnRootMismatch` so that large volumes are
not re-owned on every mount. Reading from a clone works without it, so a passing
backup step says nothing about the restore target.
