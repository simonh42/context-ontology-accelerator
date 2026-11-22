// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { OntologyStack } from "../../lib/stacks/services/ontology-stack";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import { DEFAULT_ENV, DEFAULT_RESOURCE_PREFIX } from "../../lib/constants";
import {
  GOLD_SET_KIRO_KEY_PLACEHOLDER,
  GOLD_SET_SESSION_TAG,
} from "../../lib/constructs/gold-set-worker";

const PREFIX = `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}`;

const template = (() => {
  const app = new cdk.App({
    context: {
      resource_prefix: DEFAULT_RESOURCE_PREFIX,
      env: DEFAULT_ENV,
      ecr_repository_arn:
        "arn:aws:ecr:us-east-1:123456789012:repository/coa-test",
      ecr_repository_name: "coa-test",
      ontology_engine_image_uri:
        "123456789012.dkr.ecr.us-east-1.amazonaws.com/coa-test:ontology-engine-test",
      gold_set_image_uri:
        "123456789012.dkr.ecr.us-east-1.amazonaws.com/coa-test:gold-set-test",
      "aws:cdk:bundling-stacks": [],
    },
  });
  const network = new NetworkStack(app, "GsNetwork");
  return Template.fromStack(
    new OntologyStack(app, "Gs", {
      network,
      serviceNamespace: network.serviceNamespace,
      neptuneClusterArn:
        "arn:aws:neptune-db:us-east-1:123456789012:cluster-abc123/*",
      neptuneClusterEndpoint:
        "test-neptune.cluster-abc.us-east-1.neptune.amazonaws.com",
      ontologyArtifactsBucket: cdk.aws_s3.Bucket.fromBucketName(
        network,
        "GsArtifactsBucket",
        "coa-dev-ontology-artifacts-123456789012",
      ),
      smusDomainId: "dzd-test123",
      allowedOrigin: "https://test.example.com",
    }),
  );
})();

type Statement = {
  Sid?: string;
  Effect: string;
  Action: string | string[];
  Resource: unknown;
  Condition?: Record<string, Record<string, unknown>>;
};

/** Every statement of the inline policies attached to roles whose logical id contains `rolePart`. */
function statementsOf(rolePart: string): Statement[] {
  const policies = template.findResources("AWS::IAM::Policy");
  return Object.values(policies)
    .filter((p) =>
      (p.Properties.Roles as Array<{ Ref: string }>).some((r) =>
        r.Ref.includes(rolePart),
      ),
    )
    .flatMap((p) => p.Properties.PolicyDocument.Statement as Statement[]);
}

const actions = (s: Statement) =>
  Array.isArray(s.Action) ? s.Action : [s.Action];

function workerDef() {
  const defs = template.findResources("AWS::ECS::TaskDefinition", {
    Properties: { Family: `${PREFIX}-gold-set` },
  });
  return Object.values(defs)[0];
}

describe("Validate via Gold Set worker", () => {
  test("runs on arm64 Fargate from the configured image", () => {
    const def = workerDef();
    expect(def.Properties.RuntimePlatform).toEqual({
      CpuArchitecture: "ARM64",
      OperatingSystemFamily: "LINUX",
    });
    expect(def.Properties.ContainerDefinitions[0].Image).toBe(
      "123456789012.dkr.ecr.us-east-1.amazonaws.com/coa-test:gold-set-test",
    );
  });

  test("the task role can only assume the data role with the namespace session tag", () => {
    const stmts = statementsOf("GoldSetTaskDefTaskRole");
    expect(stmts).toHaveLength(1);
    const [s] = stmts;
    expect(actions(s).sort()).toEqual(["sts:AssumeRole", "sts:TagSession"]);
    expect(s.Condition).toEqual({
      "ForAllValues:StringEquals": { "aws:TagKeys": [GOLD_SET_SESSION_TAG] },
      Null: { [`aws:RequestTag/${GOLD_SET_SESSION_TAG}`]: "false" },
    });
  });

  test("source secrets are reachable only when bound to the session's namespace", () => {
    const tag = `\${aws:PrincipalTag/${GOLD_SET_SESSION_TAG}}`;
    const wildcard = statementsOf("GoldSetDataRole").filter(
      (s) =>
        s.Resource === "*" &&
        actions(s).some((a) => a.startsWith("secretsmanager:")),
    );
    expect(wildcard.map((s) => s.Sid).sort()).toEqual([
      "ReadSourceSecretsBoundToTheNamespace",
      "RetagSourceSecretsBoundToTheNamespace",
    ]);
    for (const s of wildcard) {
      expect(s.Condition?.StringLike).toEqual({
        "secretsmanager:ResourceTag/coa:namespace": [
          tag,
          `${tag} *`,
          `* ${tag}`,
          `* ${tag} *`,
        ],
      });
    }
    const retag = wildcard.find((s) => s.Sid?.startsWith("Retag"))!;
    expect(retag.Condition?.["ForAllValues:StringEquals"]).toEqual({
      "aws:TagKeys": ["coa:namespace"],
    });
  });

  test("the data role trusts only the task role, with session tags", () => {
    template.hasResourceProperties("AWS::IAM::Role", {
      AssumeRolePolicyDocument: {
        Statement: [
          Match.objectLike({
            Action: ["sts:AssumeRole", "sts:TagSession"],
            Principal: {
              AWS: {
                "Fn::GetAtt": [
                  Match.stringLikeRegexp("GoldSetTaskDefTaskRole"),
                  "Arn",
                ],
              },
            },
          }),
        ],
      },
      MaxSessionDuration: 3600,
    });
  });

  test("the kiro-cli key secret is created holding only the placeholder", () => {
    template.hasResourceProperties("AWS::SecretsManager::Secret", {
      Name: `gold-set/${PREFIX}/kiro-api-key`,
      SecretString: GOLD_SET_KIRO_KEY_PLACEHOLDER,
    });
    expect(GOLD_SET_KIRO_KEY_PLACEHOLDER.startsWith("REPLACE")).toBe(true);
  });

  test("the engine can start the task on its own cluster and keep caller tokens", () => {
    const stmts = statementsOf("OntologyTaskDefTaskRole");
    const run = stmts.find((s) => s.Sid === "RunGoldSetTask")!;
    expect(run.Condition?.ArnEquals).toHaveProperty("ecs:cluster");
    const pass = stmts.find((s) => s.Sid === "PassGoldSetTaskRoles")!;
    expect(pass.Condition).toEqual({
      StringEquals: { "iam:PassedToService": "ecs-tasks.amazonaws.com" },
    });
    const tokens = stmts.find((s) => s.Sid === "KeepConfirmationCallerToken")!;
    expect(JSON.stringify(tokens.Resource)).toContain(
      `secret:gold-set/${PREFIX}/caller-token/*`,
    );
  });

  test("caller tokens and the key are named outside the platform secret prefix", () => {
    // Serve's ReadPlatformSecrets covers `{prefix}-*` secrets by identity.
    const names = Object.values(
      template.findResources("AWS::SecretsManager::Secret"),
    ).map((r) => r.Properties.Name as string);
    for (const name of names.filter((n) => n?.includes("gold-set"))) {
      expect(name.startsWith(`${DEFAULT_RESOURCE_PREFIX}-`)).toBe(false);
    }
  });

  test("the engine is told how to launch the task", () => {
    const engine = Object.values(
      template.findResources("AWS::ECS::TaskDefinition", {
        Properties: { Family: `${PREFIX}-ontology-engine` },
      }),
    )[0];
    const env = engine.Properties.ContainerDefinitions[0].Environment as Array<{
      Name: string;
      Value: unknown;
    }>;
    const byName = Object.fromEntries(env.map((e) => [e.Name, e.Value]));
    expect(byName.GOLD_SET_TASK_DEFINITION_ARN).toBe(`${PREFIX}-gold-set`);
    expect(byName.GOLD_SET_CONTAINER_NAME).toBe("gold-set");
    expect(byName.GOLD_SET_CALLER_TOKEN_PREFIX).toBe(
      `gold-set/${PREFIX}/caller-token/`,
    );
    for (const name of [
      "GOLD_SET_CLUSTER_ARN",
      "GOLD_SET_SUBNETS",
      "GOLD_SET_SECURITY_GROUPS",
    ]) {
      expect(byName[name]).toBeDefined();
    }
  });
});
