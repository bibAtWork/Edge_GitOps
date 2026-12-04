import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { request } from 'node:https';
import { setTimeout as sleep } from 'node:timers/promises';

const namespace = process.env.POD_NAMESPACE;
const image = process.env.EXPECTED_IMAGE;
assert.match(image, /@sha256:[a-f0-9]{64}$/);

const serviceAccount = '/var/run/secrets/kubernetes.io/serviceaccount';
const ca = await readFile(serviceAccount + '/ca.crt');

async function getKubernetesObject(groupVersion, resource, name) {
  const token = (await readFile(serviceAccount + '/token', 'utf8')).trim();
  const url = new URL('/apis/' + groupVersion + '/namespaces/' + namespace + '/' + resource + '/' + name,
    'https://kubernetes.default.svc');
  return new Promise((resolve, reject) => {
    const req = request(url, { ca, headers: { authorization: 'Bearer ' + token },
      signal: AbortSignal.timeout(6000) }, async response => {
      try {
        assert.equal(response.statusCode, 200, 'Kubernetes API status for ' + resource + '/' + name);
        const chunks = [];
        for await (const chunk of response) chunks.push(chunk);
        resolve(JSON.parse(Buffer.concat(chunks).toString('utf8')));
      } catch (error) {
        response.destroy();
        reject(error);
      }
    });
    req.on('error', reject);
    req.end();
  });
}

function requireReadyDeployment(deployment) {
  assert.equal(deployment.spec.template.spec.containers.find(container => container.name === 'web')?.image,
    image, 'Deployment image');
  assert.equal(deployment.status?.observedGeneration, deployment.metadata.generation, 'Deployment generation');
  const replicas = deployment.spec.replicas;
  assert.ok(replicas > 0 && deployment.status.updatedReplicas === replicas &&
    deployment.status.availableReplicas === replicas && deployment.status.replicas === replicas,
    'Deployment rollout is still progressing');
}

async function verify() {
  const [web, collector, db, route, policy] = await Promise.all([
    getKubernetesObject('apps/v1', 'deployments', 'screener-web'),
    getKubernetesObject('batch/v1', 'cronjobs', 'screener-collector'),
    getKubernetesObject('postgresql.cnpg.io/v1', 'clusters', 'screener-pg'),
    getKubernetesObject('gateway.networking.k8s.io/v1', 'httproutes', 'screener'),
    getKubernetesObject('gateway.envoyproxy.io/v1alpha1', 'securitypolicies', 'screener-oidc'),
  ]);
  requireReadyDeployment(web);
  assert.ok(db.status?.conditions?.some(condition => condition.type === 'Ready' && condition.status === 'True'),
    'PostgreSQL readiness');
  const template = collector.spec.jobTemplate.spec.template.spec;
  assert.equal(template.containers.find(container => container.name === 'collector')?.image, image, 'Collector image');
  assert.equal(template.initContainers.find(container => container.name === 'migrate')?.image, image, 'Collector migration image');

  for (const path of ['/', '/app.js', '/health/checks', '/api/listings?limit=1', '/api/macro', '/api/foreclosures', '/metrics']) {
    const response = await fetch('http://screener-web:3000' + path, { signal: AbortSignal.timeout(6000) });
    await response.body?.cancel();
    assert.equal(response.status, 200, 'Internal HTTP status for ' + path);
  }

  const hostname = route.spec.hostnames?.[0];
  assert.ok(hostname, 'Screener Gateway hostname');
  const issuer = new URL(policy.spec.oidc.provider.issuer);
  const publicResponse = await fetch('https://' + hostname + '/',
    { redirect: 'manual', signal: AbortSignal.timeout(8000) });
  await publicResponse.body?.cancel();
  assert.ok([302, 303].includes(publicResponse.status), 'Gateway sign-in redirect');
  const redirect = new URL(publicResponse.headers.get('location'));
  assert.equal(redirect.origin, issuer.origin, 'Keycloak origin');
  assert.ok(redirect.pathname.startsWith(issuer.pathname.replace(/\/$/, '') + '/'), 'Keycloak realm');
}

const deadline = Date.now() + 690_000;
for (;;) {
  try {
    await verify();
    console.log('Verified ' + image + ', PostgreSQL readiness, screener endpoints, TLS and Keycloak redirect.');
    break;
  } catch (error) {
    if (Date.now() >= deadline) throw error;
    console.log('Waiting for rollout: ' + error.message);
    await sleep(12_000);
  }
}
