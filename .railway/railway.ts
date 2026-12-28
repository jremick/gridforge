import { defineRailway, github, project, service, volume } from "railway/iac";

// Promote a tested main revision explicitly. A branch push must not deploy production.
const revision = "6001446a350269185905b4eebe12515f2ea6903c";

export default defineRailway((ctx) => {
  if (ctx.projectName !== "gridforge" || !ctx.isEnvironment("production")) {
    throw new Error("This configuration is only for gridforge production.");
  }

  // Preserve the existing volume and its alert thresholds.
  const data = volume("gridforge-data", {
    region: "us-west2",
    sizeMB: 5000,
    allowOnlineResize: true,
    alerts: { usage: { "80": {}, "95": {}, "100": {} } },
  });

  const web = service("gridforge-web", {
    source: github("jremick/gridforge", { branch: "main", commitSha: revision }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    start: "python3 -m gridforge.web.entrypoint",
    healthcheck: "/api/health",
    healthcheckTimeout: 120,
    deploy: { restartPolicyType: "ON_FAILURE", restartPolicyMaxRetries: 5 },
    replicas: { "us-west2": 1 },
    domains: ["gridmaps.net", "www.gridmaps.net"],
    volumeMounts: { "/data": data },
  });

  return project("gridforge", {
    variables: { managed: false },
    resources: [web, data],
  });
});
