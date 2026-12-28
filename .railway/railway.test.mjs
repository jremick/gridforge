import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import test from "node:test";
import { createRailwayContext, project } from "railway/iac";
import define from "./railway.ts";

function configuration(projectName = "gridforge", environment = "production") {
  return define(createRailwayContext({ projectName, environment }), project);
}

test("only manage GridForge production, with variables owned by Railway", () => {
  assert.throws(() => configuration("another-project"), /gridforge/);
  assert.throws(() => configuration("gridforge", "preview"), /production/);
  const config = configuration();
  assert.equal(config.name, "gridforge");
  assert.deepEqual(config.variables, { managed: false });
  assert.deepEqual(config.resources.map((r) => r.address).sort(), [
    "service.gridforge-web",
    "volume.gridforge-data",
  ]);
  for (const file of ["railway.toml", "railway.json"]) {
    assert.equal(existsSync(new URL("../" + file, import.meta.url)), false);
  }
});

test("build one pinned revision with the hosted runtime and health check", () => {
  const web = configuration().resources.find((r) => r.type === "service");
  assert.equal(web.source.type, "github");
  assert.equal(web.source.repo, "jremick/gridforge");
  assert.equal(web.source.branch, "main");
  assert.match(web.source.commitSha, /^[0-9a-f]{40}$/);
  assert.equal(web.source.image, undefined);
  assert.equal(web.build.buildEnvironment, "V3");
  assert.equal(web.build.builder, "DOCKERFILE");
  assert.equal(web.build.dockerfilePath, "Dockerfile");
  assert.equal(web.deploy.startCommand, "python3 -m gridforge.web.entrypoint");
  assert.equal(web.deploy.healthcheckPath, "/api/health");
  assert.equal(web.deploy.healthcheckTimeout, 120);
  assert.equal(web.deploy.restartPolicyType, "ON_FAILURE");
  assert.equal(web.deploy.restartPolicyMaxRetries, 5);
});

test("preserve one replica, both public domains and the existing data mount", () => {
  const { resources } = configuration();
  const web = resources.find((r) => r.type === "service");
  const data = resources.find((r) => r.type === "volume");
  assert.deepEqual(data.config, {
    region: "us-west2",
    sizeMB: 5000,
    allowOnlineResize: true,
    alerts: { usage: { "80": {}, "95": {}, "100": {} } },
  });
  assert.deepEqual(web.deploy.multiRegionConfig, { [data.config.region]: { numReplicas: 1 } });
  assert.deepEqual(web.networking.customDomains, {
    "gridmaps.net": { port: 8080 },
    "www.gridmaps.net": { port: 8080 },
  });
  assert.deepEqual(Object.keys(web.volumeAttachments), ["gridforge-data"]);
  const mount = web.volumeAttachments["gridforge-data"];
  assert.equal(mount.volume, data.address);
  assert.equal(mount.mountPath, "/data");
});
